"""Keep recurring composition work moving across provider outages and restart."""

from contextlib import closing
import json
from urllib.error import HTTPError
from uuid import UUID

import pytest

from tests.schema.check_catalog_work_boundaries_review import _poll_catalog
from tests.store_fixture_support import file_consumer_store  # noqa: F401
from tests.test_catalog_work_search import install, install_credits, provider_recording, source
from yt_playlist.composition.store import Store
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.rec import catalog_work_grooming
from yt_playlist.repos import catalog_grooming, worker_settings


@pytest.mark.parametrize('failure', [
    'disconnected', 'youtube-unavailable', 'youtube-outage', 'youtube-http503', 'musicbrainz-unavailable',
])
def test_recurring_work_retains_failed_subject_and_serves_later_evidence_after_restart(
        file_consumer_store, monkeypatch, record_property, failure):
    store = file_consumer_store
    early = source(store, 'early-credit', 'First')
    peer = store.tracks.catalog_subject(
        store.tracks.upsert_track('early-peer', 'A song', 'Peer', 'Peer album', 200, True))
    clients, _, _, _ = install_credits(monkeypatch, [early])
    assert catalog_work_grooming.run_one(store, 30, clients=clients)
    assert catalog_work_grooming._run_work_one(store, 31, clients=clients)
    assert not catalog_work_grooming._run_work_one(store, 32, clients=clients)
    before = [tuple(row) for row in store.conn.execute(
        'SELECT * FROM recording_relationships WHERE recording_id=? ORDER BY id', (early['recording_id'],))]
    state = json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE))
    clock = [state['next_at'] + 1]
    later = [source(store, video, artist) for video, artist in
             (('later-original', 'Second'), ('later-cover', 'Third'))]
    clients, _, _, _ = install_credits(monkeypatch, [early, *later])
    records = {reference: provider_recording(artist, reference, str(UUID(int=10)))
               for reference, artist in ((str(UUID(int=101)), 'Second'),
                                         (str(UUID(int=102)), 'Third'))}
    searches = install(monkeypatch, records)
    search = catalog_work_grooming.musicbrainz.recording_candidates
    youtube = clients()[1]
    get_credits = youtube.get_song_credits
    broken = True
    credit_reads = []

    def recording_candidates(title, artist, **kwargs):
        if broken and failure == 'musicbrainz-unavailable' and artist == 'First':
            raise IntegrationUnavailable('musicbrainz', 'Controlled metadata outage', clock[0] + 60, outage=False)
        return search(title, artist, **kwargs)

    def credits(reference):
        if reference.removeprefix('MPTC') == early['video_id']:
            credit_reads.append(reference)
            if broken and failure in ('youtube-unavailable', 'youtube-outage'):
                raise IntegrationUnavailable('youtube_music', 'Controlled credits outage', clock[0] + 60,
                                             outage=failure == 'youtube-outage')
            if broken and failure == 'youtube-http503':
                raise HTTPError('https://music.youtube.com/', 503, 'Unavailable', None, None)
        return get_credits(reference)

    monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', recording_candidates)
    youtube.get_song_credits = credits
    current_clients = lambda: {} if broken and failure == 'disconnected' else clients()
    first_pass = _poll_catalog(store, current_clients, clock, 4)
    retry_at = first_pass['checkpoint']['retries'][str(early['recording_id'])]
    assert first_pass['checkpoint']['cursor'] == later[-1]['recording_id']
    keys = [row['identity_key'] for row in later]
    served = first_pass['served_memberships']
    assert set(served[keys[0]]) & set(served[keys[1]])
    checkpoint = worker_settings.read(store.conn, catalog_grooming.WORK_STATE)

    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert worker_settings.read(restarted.conn, catalog_grooming.WORK_STATE) == checkpoint
        still_offline = _poll_catalog(restarted, current_clients, clock, 3)
        assert still_offline['checkpoint']['retries'] == {str(early['recording_id']): retry_at}
        assert still_offline['served_memberships'] == served
        assert [tuple(row) for row in restarted.conn.execute(
            'SELECT * FROM recording_relationships WHERE recording_id=? ORDER BY id',
            (early['recording_id'],))] == before

        broken = False
        clock[0] = max(clock[0], retry_at)
        recovered = _poll_catalog(restarted, current_clients, clock, 1)
        assert 'retries' not in recovered['checkpoint']
        assert credit_reads[-1] == 'MPTC' + early['video_id']
        assert recovered['served_memberships'] == served
        assert [tuple(row) for row in restarted.conn.execute(
            'SELECT * FROM recording_relationships WHERE recording_id=? ORDER BY id',
            (early['recording_id'],))] == before
        assert [restarted.tracks.catalog_subject(row['id']) for row in [early, peer, *later]] == [early, peer, *later]
    assert searches.count(('A song', 'Second')) == searches.count(('A song', 'Third')) == 1
    record_property('catalog_work_recovery', json.dumps({
        'failure': failure, 'first_pass': first_pass,
        'after_restart': still_offline, 'recovered': recovered,
    }))
