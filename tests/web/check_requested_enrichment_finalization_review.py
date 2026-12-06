"""Independent requested waterfalls through ordinary HTTP admission and saved rows."""
import json
from threading import get_ident
import time

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient, only_provider
from tests.home_fixture_support import without_metadata_providers
from yt_playlist.library.album_catalog import remember_album
from yt_playlist.providers import musicbrainz
from yt_playlist.providers.base import EnrichmentResult
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.usefixtures('without_metadata_providers', 'canonical_genre_matcher')


@pytest.mark.parametrize('surface', ['playlist', 'album', 'track'])
def test_requested_waterfall_publishes_only_the_requested_rows_on_the_coordinator(
        file_backed_store, monkeypatch, caplog, record_property, surface):
    store = file_backed_store
    now = time.time()
    account = store.accounts.upsert_account('Review', None, True)
    album = {'title': 'Review Album', 'artists': [{'name': 'Review Artist'}],
        'thumbnails': [{'url': 'https://example.invalid/retained-cover.jpg'}],
        'tracks': [{'videoId': source, 'title': title, 'duration': '3:00'}
                   for source, title in [('chosen-one', 'First Song'), ('chosen-two', 'Later Song')]]}
    remember_album(store, 'review-album', album)
    store.collection.replace_saved_albums([{'browse': 'review-album', 'title': 'Review Album',
                                           'artist': 'Review Artist'}])
    ids = store.tracks.track_ids_for_videos(['chosen-one', 'chosen-two'])
    selected = [ids[source] for source in ('chosen-one', 'chosen-two')]
    playlist = store.playlists.upsert_playlist(account, 'review-playlist', 'Review Playlist', 2, '', now)
    store.playlists.set_playlist_tracks(playlist, selected)
    outside = store.tracks.upsert_track('outside', 'Incidental Song', 'Review Artist',
        'Review Album', 180, album_browse_id='review-album')
    only_provider(store, 'musicbrainz')
    app = create_app(store, lambda: {account: FakeClient(albums={'review-album': album})},
                     now_fn=lambda: now, background_work=False)
    work = app.state.ctx.work
    calls, publications = [], []
    original_attempt = store.enrichment_state.repository.store_attempt

    def probe(track, _store):
        calls.append((track['id'], store.conn.execute('PRAGMA query_only').fetchone()[0],
                      work.coordinator.current, work.coordinator.writing, get_ident()))
        return EnrichmentResult('musicbrainz', {'year': '1997'}, genre_tags=('rock',))

    def publish(*args, **kwargs):
        publications.append((store.conn.execute('PRAGMA query_only').fetchone()[0],
                             work.coordinator.current, work.coordinator.writing, get_ident()))
        return original_attempt(*args, **kwargs)

    monkeypatch.setattr(musicbrainz, 'probe', probe)
    monkeypatch.setattr(store.enrichment_state.repository, 'store_attempt', publish)
    endpoint = (f'/playlist/{playlist}/enrich' if surface == 'playlist' else
                '/album/review-album/enrich' if surface == 'album' else
                f'/track/{selected[0]}/genre-lookup')
    expected = selected[:1] if surface == 'track' else selected
    with TestClient(app, base_url='http://localhost') as client:
        if surface == 'album':
            page = client.get('/album?browse=review-album')
            assert page.status_code == 200, page.text
            record_property('normal_album_page_incidental_row', 'Incidental Song' in page.text)
        response = client.post(endpoint)
        assert response.status_code == 200, response.text
        job_id = response.json()['job_id']
        assert work.wait(10), 'Requested waterfall did not complete'
        job = app.state.ctx.jobs.get(job_id)
        assert job.done and not job.error, job.error
        stream_endpoint = (f'/track/genre-lookup/events/{job_id}' if surface == 'track' else
                           f'/playlist/enrich/events/{job_id}')
        response = client.get(stream_endpoint)
        assert response.status_code == 200, response.text
        events = [json.loads(line[6:]) for line in response.text.splitlines()
                  if line.startswith('data: ')]
        record_property('entry_point', endpoint)
        record_property('provider_phases', calls)
        record_property('publication_phases', publications)
        record_property('events', events)
        record_property('saved_rows_before_scope_assertion', [
            (source, store.tracks.track_detail(source)['genre'], store.tracks.track_detail(source)['mb_year'])
            for source in [*ids, 'outside']])
        assert events[-1]['type'] == 'end' and not events[-1].get('error')
        assert [row[0] for row in calls] == expected
        assert calls and all(row[1:4] == (1, True, False) for row in calls)
        assert publications and all(row[:3] == (0, True, True) for row in publications)
        assert {row[-1] for row in calls}.isdisjoint(row[-1] for row in publications)
        for source, tid in ids.items():
            detail = store.tracks.track_detail(source)
            assert (detail['genre'], detail['mb_year']) == (('Rock', '1997') if tid in expected else (None, None))
        assert store.tracks.track_detail('outside')['mb_year'] is None
        assert store.tracks.track_detail('outside')['genre'] is None
        assert outside not in expected
        rows = [event for event in events if event['type'] == 'track']
        assert len(rows) == len(expected)
        if surface != 'track':
            assert all(row['genre'] == 'Rock' and row['year'] == '1997' for row in rows)
            assert all('Rock' in row['row_html'] and '1997' in row['row_html'] for row in rows)
        assert not [record.getMessage() for record in caplog.records if record.exc_info]
        record_property('entry_point', endpoint)
        record_property('event_stream', stream_endpoint)
        record_property('provider_phases', calls)
        record_property('publication_phases', publications)
        record_property('selected_entry_ids', expected)
        record_property('excluded_incidental_entry', outside)
        record_property('saved_rows', [(source, store.tracks.track_detail(source)['genre'],
                                       store.tracks.track_detail(source)['mb_year']) for source in ids])
        record_property('served_event_types', [event['type'] for event in events])
