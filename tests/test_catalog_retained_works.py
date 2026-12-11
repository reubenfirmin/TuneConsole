"""Composition evidence applies to uploads and covers without identifying exact copies."""
from contextlib import closing
import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from tests.store_fixture_support import file_consumer_store  # noqa: F401
from tests.test_catalog_work_search import install_credits, provider_recording, source
from yt_playlist.composition.store import Store
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.providers import musicbrainz
from yt_playlist.rec import catalog_work_grooming
from yt_playlist.repos import catalog_grooming, recording_relationships, worker_settings


def retain(store, row, payload):
    store.enrichment_state.record_metadata_observations(row['id'], 'musicbrainz',
        [musicbrainz.work_observation(payload)], run_id=uuid4().hex, now=10,
        expected_recording_id=row['recording_id'])


def outage(*_, **__):
    raise IntegrationUnavailable('musicbrainz', 'Controlled MusicBrainz HTTP 503', 60)


def upload(store, video, artist):
    entry = store.tracks.upsert_track(video, 'A song', artist, artist + ' album', 200, True)
    return store.tracks.catalog_subject(entry)


def test_retained_work_links_upload_and_different_performer_but_not_homonym(
        file_consumer_store, monkeypatch):
    store = file_consumer_store
    rows = [upload(store, 'upload', 'First'), source(store, 'cover', 'Second'),
            source(store, 'homonym', 'Third')]
    for index, row in enumerate(rows, 1):
        retain(store, row, provider_recording(row['artist'], str(UUID(int=index)),
            str(UUID(int=11 if index == 3 else 10))))
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *_, **__: pytest.fail('Repeated search'))
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_, **__: pytest.fail('Repeated details'))
    for now in (30, 31, 32):
        assert catalog_work_grooming.run_one(store, now)
    assert not catalog_work_grooming.run_one(store, 33)
    policy = store.tracks.version_policy()['confirmed_memberships']
    first, cover, unrelated = (row['identity_key'] for row in rows)
    assert set(policy[first]) & set(policy[cover])
    assert not set(policy[first]) & set(policy[unrelated])
    assert not store.conn.execute("SELECT 1 FROM recording_identifiers WHERE entity_type='recording'").fetchone()
    checkpoint = worker_settings.read(store.conn, catalog_grooming.WORK_STATE)
    assert 'retries' not in json.loads(checkpoint)
    with closing(Store(store._db_path).conn) as conn:
        assert worker_settings.read(conn, catalog_grooming.WORK_STATE) == checkpoint
    assert [store.tracks.catalog_subject(row['id']) for row in rows] == rows


@pytest.mark.parametrize('defect', ['release', 'duration', 'title', 'artist', 'partial', 'conflicting-work'])
def test_retained_lead_requires_corroboration_and_a_unique_whole_work(store, monkeypatch, defect):
    row = upload(store, 'upload', 'First')
    peer = upload(store, 'peer', 'Peer')
    retain(store, peer, provider_recording('Peer', str(UUID(int=90)), str(UUID(int=91))))
    payload = provider_recording('First', str(UUID(int=1)), str(UUID(int=10)))
    if defect == 'release':
        payload['releases'] = [{'title': 'Other album'}]
    elif defect == 'duration':
        payload['length'] = 250000
    elif defect == 'title':
        payload['title'] = 'A song (Part 2)'
    elif defect == 'artist':
        payload['artist-credit'][0]['name'] = 'Other performer'
        payload['artist-credit'][0]['artist']['name'] = 'Other performer'
    elif defect == 'partial':
        payload['relations'][0]['attributes'] = ['partial']
    if defect == 'conflicting-work':
        # Both independently retained references must be considered together.
        store.enrichment_state.record_metadata_observations(row['id'], 'musicbrainz', [
            musicbrainz.work_observation(payload), musicbrainz.work_observation(
                provider_recording('First', str(UUID(int=2)), str(UUID(int=11))))],
            run_id=uuid4().hex, now=20, expected_recording_id=row['recording_id'])
    else:
        retain(store, row, payload)
    monkeypatch.setattr(musicbrainz, 'recording_candidates', outage)
    monkeypatch.setattr(musicbrainz, 'recording_details', outage)
    if defect == 'conflicting-work':
        assert catalog_work_grooming.run_one(store, 30)
    else:
        with pytest.raises(IntegrationUnavailable):
            catalog_work_grooming.run_one(store, 30)
    assert row['identity_key'] not in store.tracks.version_policy()['confirmed_memberships']


def test_saved_upload_leads_are_checked_and_retained_across_restart(file_consumer_store, monkeypatch):
    store = file_consumer_store
    row = upload(store, 'upload', 'First')
    peer = upload(store, 'peer', 'Peer')
    retain(store, peer, provider_recording('Peer', str(UUID(int=90)), str(UUID(int=91))))
    refs = [str(UUID(int=index)) for index in (1, 2)]
    for reference in refs:
        with store.conn.atomic():
            store.conn.execute('''
                INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,
                                                  input_video_id,status)
                VALUES (?,'musicbrainz','recording',?,'musicbrainz','upload','candidate')
            ''', (row['recording_id'], reference))
    wrong = provider_recording('First', refs[0], str(UUID(int=11)))
    wrong['length'] = 100000
    right = provider_recording('First', refs[1], str(UUID(int=10)))
    payloads, reads = dict(zip(refs, (wrong, right))), []

    def details(reference, **_):
        reads.append(reference)
        return payloads[reference]

    monkeypatch.setattr(musicbrainz, 'recording_details', details)
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *_, **__: pytest.fail('Needless search'))
    assert catalog_work_grooming.run_one(store, 30)
    assert reads == refs
    assert catalog_work_grooming.run_one(store, 31)
    assert not catalog_work_grooming.run_one(store, 32)
    assert {payload['id'] for payload in store.tracks.catalog_work_recordings(row['recording_id'])} == set(refs)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_, **__: pytest.fail('Needless repeat'))
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert catalog_work_grooming.run_one(restarted, 33 + catalog_grooming.WORK_REVISIT_SECONDS)
        assert row['identity_key'] in restarted.tracks.version_policy()['confirmed_memberships']
        assert [item[0] for item in restarted.conn.execute(
            "SELECT status FROM recording_identifiers WHERE entity_type='recording' ORDER BY value")] == [
                'candidate', 'candidate']
        assert restarted.tracks.catalog_subject(row['id']) == row


def test_completed_empty_work_observation_can_gain_a_work_on_revisit(store, monkeypatch):
    row = upload(store, 'upload', 'First')
    peer = upload(store, 'peer', 'Peer')
    retain(store, peer, provider_recording('Peer', str(UUID(int=90)), str(UUID(int=91))))
    reference = str(UUID(int=1))
    payload = provider_recording('First', reference, str(UUID(int=10)))
    retain(store, row, {**payload, 'relations': []})
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_, **__: payload)
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *_, **__: [])
    assert catalog_work_grooming.run_one(store, 30)
    assert row['identity_key'] in store.tracks.version_policy()['confirmed_memberships']


def test_pending_work_suggestion_supplies_a_recording_lead_without_an_exact_identifier(store, monkeypatch):
    row = upload(store, 'upload', 'First')
    peer = upload(store, 'peer', 'Peer')
    retain(store, peer, provider_recording('Peer', str(UUID(int=90)), str(UUID(int=91))))
    reference = str(UUID(int=1))
    payload = provider_recording('First', reference, str(UUID(int=10)))
    with store.conn.atomic():
        recording_relationships.offer_musicbrainz_composition(store.conn, row['recording_id'],
            musicbrainz.work_candidate(reference, payload), 10)
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_, **__: payload)
    monkeypatch.setattr(musicbrainz, 'recording_candidates', lambda *_, **__: pytest.fail('Lost pending lead'))
    assert catalog_work_grooming.run_one(store, 30)
    assert row['identity_key'] in store.tracks.version_policy()['confirmed_memberships']
    assert not store.conn.execute("SELECT 1 FROM recording_identifiers WHERE entity_type='recording'").fetchone()


@pytest.mark.parametrize('defect', [None, 'unrelated-alias', 'wrong-artist-id', 'uncredited-writer', 'outage'])
def test_retained_work_lead_requires_exact_video_writers_and_their_provider_identities(
        store, monkeypatch, defect):
    capture = json.loads((Path(__file__).parent / 'fixtures/salva_mea_work_evidence.json').read_text())
    row = source(store, 'original', 'First')
    peer = source(store, 'peer', 'Peer')
    # The recording lead has a different release and length. Only its work ID
    # can be investigated; its work is independently proved by exact credits.
    lead = provider_recording('First', str(UUID(int=1)), capture['work']['id'])
    lead['relations'][0]['work']['title'] = 'A song'
    lead['length'] = 400000
    retain(store, row, lead)
    clients, _, credits, _ = install_credits(monkeypatch, [row, peer])
    credits['original']['written_by']['data'] = ['Maxwell Fraser', 'Ayalah Bentovim', 'Rollo Armstrong']
    work = {**capture['work'], 'title': 'A song'}
    artists = {artist['id']: artist for artist in capture['artists']}
    if defect == 'unrelated-alias':
        artists[capture['artists'][0]['id']] = {**capture['artists'][0], 'aliases': [{'name': 'Another writer'}]}
    elif defect == 'wrong-artist-id':
        artists[capture['artists'][0]['id']] = {**capture['artists'][0], 'id': str(UUID(int=99))}
    elif defect == 'uncredited-writer':
        credits['original']['written_by']['data'].append('Another writer')
    monkeypatch.setattr(musicbrainz, 'work_candidates', lambda *_, **__: pytest.fail('Lost retained work lead'))
    monkeypatch.setattr(musicbrainz, 'recording_details', lambda *_, **__: {})
    monkeypatch.setattr(musicbrainz, 'work_details', lambda *_, **__: work)
    monkeypatch.setattr(musicbrainz, 'artist_details', outage if defect == 'outage'
                        else lambda reference, **_: artists[reference])
    if defect == 'outage':
        with pytest.raises(IntegrationUnavailable):
            catalog_work_grooming._run_work_one(store, 30, clients=clients)
        assert row['identity_key'] not in store.tracks.version_policy()['confirmed_memberships']
        assert 'retries' not in json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE, '{}'))
    else:
        assert catalog_work_grooming._run_work_one(store, 30, clients=clients)
        assert (row['identity_key'] in store.tracks.version_policy()['confirmed_memberships']) == (defect is None)
