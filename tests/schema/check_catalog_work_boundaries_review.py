"""Independent recurring-work coverage across a disconnected credit lookup."""

from contextlib import closing
import json
import logging
from types import SimpleNamespace
from uuid import UUID

import pytest

from tests.store_fixture_support import file_consumer_store  # noqa: F401
from tests.test_catalog_work_search import install, install_credits, peer_upload, provider_recording, source
from yt_playlist.composition.store import Store
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.rec import catalog_work_grooming, rec_worker
from yt_playlist.repos import catalog_grooming, recording_relationships, worker_settings


def _observed(store):
    return {
        'checkpoint': json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE, '{}')),
        'served_memberships': store.tracks.version_policy()['confirmed_memberships'],
        'current_work_proof': [
            {
                'recording_id': row['recording_id'],
                'work_id': row['work_id'],
                'status': row['status'],
                'evidence': recording_relationships.relationship_evidence(
                    store.conn, row['recording_id'], row['id']
                ),
            }
            for row in store.conn.execute(f'''
                SELECT l.id,l.recording_id,l.work_id,l.status FROM recording_relationships l
                WHERE l.kind='performance_of' AND {recording_relationships.CURRENT}
                ORDER BY l.recording_id,l.id
            ''')
        ],
    }


def _poll_catalog(store, clients, clock, turns):
    """Run scheduled catalog turns with controlled time, without other jobs."""
    waits = []
    context = SimpleNamespace(store=store, client_provider=clients, now_fn=lambda: clock[0],
                              logger=logging.getLogger('catalog-boundary-review'))
    worker = rec_worker.RecWorker(context)
    try:
        for _ in range(turns):
            again = worker._catalog_work_turn()
            assert again is not None
            waits.append(again.after)
            clock[0] += again.after
        return {'turns': turns, 'requested_waits': waits, **_observed(store)}
    finally:
        worker.preparation.close()


@pytest.mark.parametrize('initial_connection', ['disconnected', 'temporary-outage', 'connected-control'])
def test_later_musicbrainz_work_is_not_blocked_by_disconnected_early_credits(
        file_consumer_store, monkeypatch, record_property, initial_connection):
    store = file_consumer_store
    early = source(store, 'early-credit', 'First')
    # Catalog work investigates shared song families. Give the initial song a
    # peer so its retained proof exists before the later official recordings.
    peer = peer_upload(store)
    clients, _, _, _ = install_credits(monkeypatch, [early])
    # A completed first cycle establishes real retained proof. The ordinary
    # revisit will reconsider it after independently processable songs arrive.
    assert catalog_work_grooming.run_one(store, 30, clients=clients)
    assert catalog_work_grooming.run_one(store, 31, clients=clients)
    assert not catalog_work_grooming.run_one(store, 32, clients=clients)
    prior = _observed(store)
    assert prior['current_work_proof']
    later = [source(store, video, artist) for video, artist in
             (('later-original', 'Second'), ('later-cover', 'Third'))]
    clients, _, _, _ = install_credits(monkeypatch, [early, *later])
    work = str(UUID(int=10))
    records = {reference: provider_recording(artist, reference, work)
               for reference, artist in ((str(UUID(int=101)), 'Second'),
                                         (str(UUID(int=102)), 'Third'))}
    searches = install(monkeypatch, records)
    clock = [prior['checkpoint']['next_at'] + 1]
    connection = {'mode': initial_connection}
    current_clients = lambda: {} if connection['mode'] == 'disconnected' else clients()
    youtube = clients()[1]
    get_credits = youtube.get_song_credits

    def credits(reference):
        if connection['mode'] == 'temporary-outage' and reference.removeprefix('MPTC') == 'early-credit':
            raise IntegrationUnavailable('youtube_music', 'Controlled temporary credit outage', clock[0] + 60)
        return get_credits(reference)

    youtube.get_song_credits = credits
    turns = len([early, peer, *later])
    before_restart = _poll_catalog(store, current_clients, clock, turns)
    before_restart['metadata_searches'] = list(searches)
    # Reopen through a separate real Store. No queue or cursor is rewritten.
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert _observed(restarted) == {
            key: before_restart[key] for key in
            ('checkpoint', 'served_memberships', 'current_work_proof')}
        searches.clear()
        after_restart = _poll_catalog(restarted, current_clients, clock, turns)
        after_restart['metadata_searches'] = list(searches)
        connection['mode'] = 'connected-control'
        searches.clear()
        reconnected = _poll_catalog(restarted, current_clients, clock, turns)
        reconnected['metadata_searches'] = list(searches)
    report = {
        'initial_connection': initial_connection,
        'entry_point': 'RecWorker._catalog_work_turn with ordinary catalog_work_grooming.run_one',
        'transport': 'controlled MusicBrainz metadata and YouTube credits; accelerated poll waits',
        'records': [early, *later], 'prior_proof': prior,
        'before_restart': before_restart, 'after_restart': after_restart,
        'reconnected': reconnected,
    }
    record_property('catalog_work_boundary_evidence', json.dumps(report))
    print(json.dumps({name: {key: report[name][key] for key in
                            ('checkpoint', 'served_memberships', 'metadata_searches', 'requested_waits')}
                      for name in ('before_restart', 'after_restart', 'reconnected')}, indent=2))
    early_proof = prior['current_work_proof']
    for stage in (before_restart, after_restart, reconnected):
        assert [row for row in stage['current_work_proof']
                if row['recording_id'] == early['recording_id']] == early_proof
    keys = [row['identity_key'] for row in later]
    completed = reconnected['served_memberships']
    assert completed.get(keys[0]) and set(completed[keys[0]]) & set(completed.get(keys[1], ())), report
    # The availability of early credits must not govern these two recordings:
    # each has independently attributable recording/release/composition proof.
    for phase, stage in (('before_restart', before_restart), ('after_restart', after_restart)):
        served = stage['served_memberships']
        assert served.get(keys[0]) and set(served[keys[0]]) & set(served.get(keys[1], ())), (
            f'{phase}: disconnected early credits prevented later MusicBrainz work', stage)
