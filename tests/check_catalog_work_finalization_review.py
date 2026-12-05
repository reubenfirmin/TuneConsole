"""Independent catalog matching through its recurring scheduler and finalizers."""
import json
import logging
from threading import Event, get_ident
from types import SimpleNamespace
from uuid import UUID

import pytest

from tests.test_catalog_work_search import install_credits, provider_recording, source
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming, catalog_work_grooming
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.repos import catalog_grooming, recording_relationships, worker_settings


@pytest.mark.parametrize('early_outcome', ['disconnected', 'temporary-failure', 'malformed-credits'])
def test_recurring_work_keeps_prior_proof_and_later_matches_then_retries_after_restart(
        file_backed_store, monkeypatch, record_property, early_outcome):
    store = file_backed_store
    first = source(store, 'first', 'First')
    subjects = [first]
    work_reference, contrary_work = str(UUID(int=10)), str(UUID(int=11))
    stage, clock, current = ['seed'], [100.], [None]
    acquisitions, publications, turns = [], [], []
    monkeypatch.setattr(catalog_source_grooming, 'run_one', lambda *_: False)
    monkeypatch.setattr(catalog_artist_grooming, 'run_one', lambda *_: False)

    def phase(operation):
        return (stage[0], operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident())

    def checkpoint():
        return json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE, '{}'))

    def proof():
        return [dict(row) for row in store.conn.execute(f'''
            SELECT l.recording_id,l.work_id,l.status,l.evidence FROM recording_relationships l
            WHERE l.kind='performance_of' AND l.recording_id=? AND {recording_relationships.CURRENT}
            ORDER BY l.id
        ''', (first['recording_id'],))]

    def setup_providers():
        clients, _, _, _ = install_credits(monkeypatch, subjects)
        youtube = clients()[1]
        get_song, get_credits = youtube.get_song, youtube.get_song_credits

        def song(video):
            acquisitions.append(phase('song:' + video))
            return get_song(video)

        def credits(reference):
            acquisitions.append(phase('credits:' + reference))
            if stage[0] == 'partial' and reference.removeprefix('MPTC') == 'first':
                if early_outcome == 'temporary-failure':
                    raise IntegrationUnavailable('youtube_music', 'controlled credit outage', clock[0] + 60)
                if early_outcome == 'malformed-credits':
                    return {'written_by': {'data': ['Writer', None]}}
            return get_credits(reference)

        def recordings(title, artist, **_kwargs):
            acquisitions.append(phase('recording-search:' + artist))
            if artist == 'First':
                return []
            reference = str(UUID(int={'Second': 101, 'Third': 102, 'Contrary': 103}[artist]))
            return [provider_recording(artist, reference,
                                      contrary_work if artist == 'Contrary' else work_reference)]

        def details(reference, **_kwargs):
            acquisitions.append(phase('recording-details:' + reference))
            artist = {str(UUID(int=101)): 'Second', str(UUID(int=102)): 'Third',
                      str(UUID(int=103)): 'Contrary'}[reference]
            return provider_recording(artist, reference,
                                      contrary_work if artist == 'Contrary' else work_reference)

        youtube.get_song, youtube.get_song_credits = song, credits
        monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', recordings)
        monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_details', details)
        for name in ('work_candidates', 'work_details'):
            original = getattr(catalog_work_grooming.musicbrainz, name)

            def observed(*args, _target=original, _name=name, **kwargs):
                acquisitions.append(phase(_name))
                return _target(*args, **kwargs)

            monkeypatch.setattr(catalog_work_grooming.musicbrainz, name, observed)
        return lambda: {} if stage[0] == 'partial' and early_outcome == 'disconnected' else clients()

    def run_stage(done):
        clients = setup_providers()
        worker = RecWorker(SimpleNamespace(store=store, client_provider=clients,
                           now_fn=lambda: clock[0], logger=logging.getLogger(__name__)))
        work = current[0] = worker.work
        finalize = work.coordinator.finalize
        completed = Event()

        def observed_finalize(target, *args, **kwargs):
            def publish(*values, **options):
                publications.append(phase(getattr(target, '__qualname__', type(target).__name__)))
                return target(*values, **options)
            return finalize(publish, *args, **kwargs)

        monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
        actual_turn = worker._catalog_work_turn

        def turn():
            turns.append(phase('recurring-catalog-work'))
            result = actual_turn()
            if done():
                completed.set()
            return result

        worker._periodic('catalog work', turn, 60, 0)
        try:
            assert completed.wait(20), (stage[0], checkpoint(), store.tracks.version_policy(), turns)
            assert work.wait(5)
        finally:
            worker.shutdown()
            worker.join(5)
            work.close_admission()
            work.coordinator.shutdown()
            assert work.coordinator.join(5)

    run_stage(lambda: bool(proof()) and 'next_at' in checkpoint())
    retained = proof()
    assert retained
    first_credit = store.enrichment_state.source_observation(first['id'], 'youtube', 'item', 'first',
                                                            'song_credits')
    assert first_credit and first_credit['writers'] == ['writer']
    subjects.extend(source(store, video, artist) for video, artist in
                    [('second', 'Second'), ('third', 'Third'), ('contrary', 'Contrary')])
    original_subjects = [store.tracks.catalog_subject(row['id']) for row in subjects]
    stage[0], clock[0] = 'partial', 103 + catalog_grooming.WORK_REVISIT_SECONDS
    run_stage(lambda: checkpoint().get('cursor', 0) >= subjects[-1]['recording_id'])
    partial_checkpoint = checkpoint()
    partial_memberships = store.tracks.version_policy()['confirmed_memberships']
    record_property('partial_checkpoint', partial_checkpoint)
    record_property('partial_served_memberships', partial_memberships)
    record_property('retained_early_proof', retained)
    assert proof() == retained
    assert store.enrichment_state.source_observation(first['id'], 'youtube', 'item', 'first',
                                                     'song_credits') == first_credit
    retry_at = partial_checkpoint['retries'][str(first['recording_id'])]
    second, third, contrary = [row['identity_key'] for row in subjects[1:]]
    assert set(partial_memberships[second]) & set(partial_memberships[third])
    assert not set(partial_memberships[second]) & set(partial_memberships.get(contrary, ()))
    stage[0], clock[0] = 'recovered', retry_at + 1
    run_stage(lambda: str(first['recording_id']) not in checkpoint().get('retries', {}))
    final_memberships = store.tracks.version_policy()['confirmed_memberships']
    record_property('final_checkpoint', checkpoint())
    record_property('final_served_memberships', final_memberships)
    record_property('acquisition_phases', acquisitions)
    record_property('publication_phases', publications)
    record_property('recurring_turn_phases', turns)
    assert proof() == retained
    assert final_memberships == partial_memberships
    assert [store.tracks.catalog_subject(row['id']) for row in subjects] == original_subjects
    assert any(row[0] == 'recovered' and row[1] == 'credits:MPTCfirst' for row in acquisitions)
    assert acquisitions and all(row[2:4] == (1, True) for row in acquisitions + turns)
    assert publications and all(row[2:4] == (0, True) for row in publications)
    record_property('entry_point', 'RecWorker._periodic -> _catalog_work_turn -> catalog_work_grooming.run_one')
