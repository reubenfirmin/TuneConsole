"""Shared song saves admit real cached recordings on a private Library snapshot."""

from contextlib import closing
import json
from time import time

from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.test_playlist_mirroring import MirrorClient
from yt_playlist.core import paths
from yt_playlist.core.command_contract import PREFIX
from yt_playlist.core.store import Store
from yt_playlist.repos.recording_library import RECORDINGS_SQL
from yt_playlist.web.app import create_app


def test_shared_song_saves_admit_actual_cached_recordings(tmp_path, monkeypatch):
    report = {}
    database = managed_database(report=report)
    if database is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(paths, 'logs_dir', lambda: tmp_path / 'logs')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(database)
    with closing(store.conn) as conn:
        store.init_schema()
        # Never execute the owner's configured commands when test saves emit events.
        for key in store.settings.get_settings_with_prefix(PREFIX):
            store.settings.delete_setting(key)
        cached = [dict(row) for row in conn.execute(f'''
            SELECT t.id source_id,t.recording_id,t.title,t.artist,t.video_id,t.duration_s
            FROM catalog_tracks t JOIN recordings r ON r.id=t.recording_id
            JOIN track_sources s ON s.id=t.id
            WHERE r.redirect_recording_id IS NULL
              AND r.id NOT IN (SELECT recording_id FROM ({RECORDINGS_SQL}))
              AND s.source_type='youtube' AND t.video_id IS NOT NULL
              AND coalesce(s.available,1)=1 AND length(trim(t.title))>0
              AND EXISTS(SELECT 1 FROM recording_vibes v WHERE v.recording_id=r.id)
            GROUP BY t.recording_id ORDER BY t.recording_id LIMIT 5
        ''')]
        # Four distinct writes cover create/add and catalog/recording identities;
        # an unrelated real scored record challenges unintended catalog admission.
        assert len(cached) == 5, 'Need real scored cached records outside Library'
        # The later Eelke Kleijn tracks share an album, which legitimately joins
        # Library once one album song is in an ordinary playlist (#1363).
        # Keep the different-artist record as the unrelated cached control.
        negative = cached[0]
        accounts = store.accounts.get_accounts()
        assert accounts
        account = next((row.id for row in accounts if row.is_master), accounts[0].id)
        destination = store.playlists.create_device_playlist(
            'Independent song-add review', [], account_id=account, now=time(), allow_empty=True)
        app = create_app(store, dict, background_work=False)

        class NamedMirror(MirrorClient):
            def _track(self, video):
                item = super()._track(video)
                detail = store.tracks.track_detail(video)
                item.update(title=detail['title'], artists=[{'name': detail['artist']}])
                return item

        mirror = NamedMirror()
        expected_order, observations = [], []
        with TestClient(app, base_url='http://localhost') as client:
            for row, (operation, identity) in zip(cached[1:], (
                    ('create', 'catalog'), ('create', 'recording'),
                    ('add', 'catalog'), ('add', 'recording'))):
                song = {'title': row['title'], 'artist': row['artist']}
                song.update({'video_id': row['video_id']} if identity == 'catalog'
                            else {'recording_id': row['recording_id']})
                if operation == 'create':
                    response = client.post('/songs/create-playlist', json={
                        'name': 'Independent song-create ' + identity, 'song': song})
                    assert response.status_code == 200, response.text
                    playlist = int(response.json()['url'].rsplit('/', 1)[-1])
                    expected = [row['recording_id']]
                else:
                    response = client.post('/songs/add-to-playlist', json={
                        'playlist_id': destination, 'song': song})
                    assert response.status_code == 200, response.text
                    playlist = destination
                    expected_order.append(row['recording_id'])
                    expected = list(expected_order)
                saved = store.playlists.device_playlist(playlist)
                assert [item['recording_id'] for item in saved['entries']] == expected
                entry = next(item for item in saved['entries']
                             if item['recording_id'] == row['recording_id'])
                membership = conn.execute('SELECT library_origin,library_added_at FROM track_sources '
                    'WHERE id=?', (entry['track_source_id'],)).fetchone()
                assert membership['library_origin'] and membership['library_added_at']
                assert conn.execute(f'SELECT 1 FROM ({RECORDINGS_SQL}) WHERE recording_id=?',
                                    (row['recording_id'],)).fetchone()
                query = ' '.join((row['title'], row['artist'] or ''))
                found = store.search.omni_search(query)
                songs = [item for section in found['sections'] if section['kind'] == 'songs'
                         for item in section['rows']]
                assert any(item['song']['recording_id'] == row['recording_id'] for item in songs)
                rendered = client.get('/search/omni', params={'q': query})
                assert rendered.status_code == 200
                assert f'data-library-video="{entry["primary_video_id"]}"' in rendered.text
                assert not conn.execute(f'SELECT 1 FROM ({RECORDINGS_SQL}) WHERE recording_id=?',
                                        (negative['recording_id'],)).fetchone(), {
                    'operation': operation, 'identity': identity, 'selected': row, 'negative': negative,
                    'negative_sources': [dict(item) for item in conn.execute(
                        'SELECT id,video_id,library_origin,library_added_at FROM track_sources '
                        'WHERE recording_id=?', (negative['recording_id'],))]}
                assert store.playlists.repository.mirror_batch(after=playlist - 1, limit=1) == [playlist]
                assert store.playlists.reconcile_mirror(playlist, {account: mirror}) == 'confirmed'
                mirrored = store.playlists.get_playlist(playlist)
                assert mirrored.account_id == account
                expected_videos = [item['primary_video_id'] for item in saved['entries']]
                assert [item['videoId'] for item in mirror.get_playlist(
                    mirrored.provider_playlist_id)['tracks']] == expected_videos
                observations.append({'operation': operation, 'identity': identity,
                    'title': row['title'], 'artist': row['artist'],
                    'recording_id': row['recording_id'], 'saved_source_id': entry['track_source_id'],
                    'video_id': entry['primary_video_id'], 'playlist_id': playlist,
                    'recording_order': expected, 'mirror_videos': expected_videos,
                    'library_search_status': rendered.status_code})
        report.update(observations=observations, excluded_scored_recording=negative['recording_id'])
        report_file('song-playlist-membership.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2))
