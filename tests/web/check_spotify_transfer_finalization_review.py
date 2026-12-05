"""Normal Spotify upload/selection/import under the worker publication contract."""
import re
from threading import get_ident

import pytest
from fastapi.testclient import TestClient

from tests.conftest import _track
from tests.test_playlist_mirroring import MirrorClient
from tests.test_spotify_album_import import AlbumClient
from tests.test_spotify_library_import import _zip
from yt_playlist.controllers import spotify_library
from yt_playlist.library.spotify_transfer_composition import commands
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('early_result', ['lookup-timeout', 'confirmed-miss', 'save-rejected'])
def test_http_spotify_transfer_preserves_playlist_and_later_album_then_retries_only_missing_album(
        file_backed_store, monkeypatch, record_property, early_result):
    store = file_backed_store
    account = store.accounts.upsert_account('Review', None, True)
    connected = [False]
    acquired, publications = [], []
    current = [None]

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident())

    class Provider(AlbumClient):
        def search(self, query, filter='songs', **options):
            acquired.append(phase('search:' + query))
            if query == 'One Artist' and not connected[0]:
                if early_result == 'lookup-timeout':
                    raise TimeoutError('Controlled early album timeout')
                if early_result == 'confirmed-miss':
                    return []
            if filter == 'songs':
                return [self._catalog['yt-song']] if query == 'Song Artist' else []
            return super().search(query, filter, **options)

        def get_album(self, browseId):
            acquired.append(phase('album:' + browseId))
            return super().get_album(browseId)

        def rate_playlist(self, playlist_id, rating):
            acquired.append(phase('save:' + playlist_id))
            if playlist_id == 'OLAK-One' and not connected[0] and early_result == 'save-rejected':
                return {'status': 'STATUS_FAILED'}
            return super().rate_playlist(playlist_id, rating)

        def get_song(self, videoId):
            acquired.append(phase('song:' + videoId))
            return super().get_song(videoId)

    provider, mirror = Provider(), MirrorClient()
    provider._catalog['yt-song'] = _track('yt-song', 'Song', 'Artist', album='Record')
    actual_track = mirror._track

    def mirror_track(video):
        return {**provider._catalog[video], 'setVideoId': actual_track(video)['setVideoId']}

    monkeypatch.setattr(mirror, '_track', mirror_track)
    for method in ('get_library_playlists', 'get_playlist', 'create_playlist',
                   'add_playlist_items', 'remove_playlist_items', 'edit_playlist', 'delete_playlist'):
        actual = getattr(mirror, method)

        def remote(*args, _actual=actual, _method=method, **kwargs):
            acquired.append(phase(_method))
            return _actual(*args, **kwargs)

        monkeypatch.setattr(provider, method, remote, raising=False)
    monkeypatch.setattr(spotify_library, 'with_retry', lambda fn, **_kwargs: fn())
    def source_metadata(uri):
        acquired.append(phase('spotify-source:' + uri))
        return None

    def linked_releases(url):
        acquired.append(phase('linked-releases:' + url))
        return []

    monkeypatch.setattr('yt_playlist.providers.spotify.track_metadata', source_metadata)
    monkeypatch.setattr('yt_playlist.providers.musicbrainz.linked_releases', linked_releases)
    payload = _zip({
        'Playlist1.json': {'playlists': [{'name': 'Review imported songs', 'items': [
            {'track': {'trackName': 'Song', 'artistName': 'Artist', 'albumName': 'Record',
                       'trackUri': 'spotify:track:review-song'}} for _ in range(2)]}]},
        'YourLibrary.json': {'albums': [{'album': title, 'artist': 'Artist',
                                        'uri': 'spotify:album:' + title} for title in ('One', 'Two')]},
    })
    app = create_app(store, lambda: {account: provider}, now_fn=lambda: 1000., background_work=False)
    ctx = app.state.ctx
    current[0] = ctx.work
    finalize = ctx.work.coordinator.finalize

    def observed_finalize(target, *args, **kwargs):
        def publish(*values, **options):
            publications.append(phase(getattr(target, '__qualname__', type(target).__name__)))
            return target(*values, **options)
        return finalize(publish, *args, **kwargs)

    monkeypatch.setattr(ctx.work.coordinator, 'finalize', observed_finalize)
    with TestClient(app, base_url='http://localhost') as http:
        def run():
            response = http.post('/import/spotify-library', files={
                'file': ('account-data.zip', payload, 'application/zip')})
            assert response.status_code == 200, response.text
            token = re.search(r'name="selection_token" value="([^"]+)"', response.text)[1]
            response = http.post('/import/spotify-library/start', data={
                'selection_token': token, 'identity_id': str(account),
                'playlist_index': '0', 'include_albums': 'on'})
            assert response.status_code == 200, response.text
            assert ctx.work.wait(10), 'The ordinary Spotify import did not finish'
            job = commands(ctx).reports.current()
            assert job and job['status'] == 'done', job
            response = http.get('/import/spotify-library/status')
            assert response.headers.get('HX-Redirect') == '/import/spotify-library/report'
            response = http.get('/import/spotify-library/report')
            record_property('report_page', {'url': str(response.url), 'headings': re.findall(r'<h1[^>]*>(.*?)</h1>', response.text),
                                            'playlist_rows': job['report']['details']['playlists']})
            assert response.status_code == 200 and '<h1>Spotify import results</h1>' in response.text, (
                str(response.url), re.findall(r'<h1[^>]*>(.*?)</h1>', response.text), job)
            return job['report']

        first = run()
        record_property('first_report', first)
        assert first['tracks_imported'] == 2 and first['playlists_imported'] == 1
        assert first['albums_imported'] == first['albums_unmatched'] == 1
        assert [row['status'] for row in first['details']['albums']] == ['unmatched', 'imported']
        assert provider.album_ratings == [('OLAK-Two', 'LIKE')]
        assert {row['browse'] for row in store.collection.get_saved_albums(account_id=account)} == {'MPRE-Two'}
        playlists = store.playlists.get_playlists()
        playlist, = [row for row in playlists if row.title == 'Review imported songs']
        saved = store.playlists.device_playlist(playlist.id)
        occurrence_ids = [row['id'] for row in saved['entries']]
        assert len(occurrence_ids) == len(set(occurrence_ids)) == 2
        remote = store.playlists.repository.mirror_state(playlist.id)['provider_playlist_id']
        assert [row['videoId'] for row in mirror.playlists[remote]['tracks']] == ['yt-song', 'yt-song']
        assert mirror.creations == 1
        connected[0] = True
        second = run()
        record_property('second_report', second)
        record_property('provider_phases', acquired)
        record_property('publication_phases', publications)
        record_property('saved_occurrence_ids', occurrence_ids)
        record_property('remote_sequence', [row['videoId'] for row in mirror.playlists[remote]['tracks']])
        assert second['albums_imported'] == second['albums_skipped'] == 1
        assert second['albums_unmatched'] == 0 and second['tracks_imported'] == 0
        assert provider.album_ratings == [('OLAK-Two', 'LIKE'), ('OLAK-One', 'LIKE')]
        assert {row['browse'] for row in store.collection.get_saved_albums(account_id=account)} == {
            'MPRE-One', 'MPRE-Two'}
        assert store.playlists.device_playlist(playlist.id) == saved
        assert mirror.creations == 1
        assert [row['videoId'] for row in mirror.playlists[remote]['tracks']] == ['yt-song', 'yt-song']
        assert acquired and all(row[1:3] == (1, True) for row in acquired)
        assert publications and all(row[1:3] == (0, True) for row in publications)
        assert store.settings.get_setting('spotify_library_imported_at') == '1000.0'
        record_property('entry_point', 'HTTP ZIP upload -> selection -> start -> saved report/status')
