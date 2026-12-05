"""Private actual-library check: ordered mixed sources survive a store reopen."""

from contextlib import closing
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database
from tests.library_image.mixed_sources import recording_cases
from yt_playlist.core import updatecheck
from yt_playlist.core.music_api_contract import CreateMusicPlaylist, PlayMusic
from yt_playlist.core.store import Store
from yt_playlist.library.music_api_composition import music_api
from yt_playlist.web.app import create_app


def test_real_mixed_playlist_reorder_survives_app_restart(monkeypatch):
    path = managed_database()
    assert path is not None
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        recordings, sources = recording_cases(store)
        local_only, dual, youtube_only = recordings
        assert set(sources[local_only]) == {'local'}
        assert {'local', 'youtube'} <= set(sources[dual])
        assert set(sources[youtube_only]) == {'youtube'}
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            api = music_api(app.state.ctx)
            created = api.create_playlist(CreateMusicPlaylist(name='Private restart check', tracks=[
                {'track_id': local_only},
                {'track_id': dual, 'source_pin_id': sources[dual]['local']['id']},
                {'track_id': dual, 'source_pin_id': sources[dual]['youtube']['id']},
                {'track_id': youtube_only},
            ]))
            assert created['status'] == 'confirmed', created
            playlist_id = created['playlist_id']
            before = store.playlists.device_playlist(playlist_id)
            ids = [entry['id'] for entry in before['entries']]
            assert len(set(ids)) == 4
            assert store.playlists.edit_device_playlist(
                playlist_id, before['content_hash'], 'move', occurrence=ids[3], before=ids[0]
            )
            reordered = store.playlists.device_playlist(playlist_id)
            assert [entry['id'] for entry in reordered['entries']] == [ids[3], ids[0], ids[1], ids[2]]

    reopened = Store(path)
    with closing(reopened.conn):
        reopened.init_schema()
        persisted = reopened.playlists.device_playlist(playlist_id)
        assert [entry['id'] for entry in persisted['entries']] == [ids[3], ids[0], ids[1], ids[2]]
        assert [entry['source_pin_id'] for entry in persisted['entries']] == [
            None, None, sources[dual]['local']['id'], sources[dual]['youtube']['id'],
        ]
        app = create_app(reopened, dict, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            queue = music_api(app.state.ctx).queue(PlayMusic(kind='playlist', id=playlist_id))
            assert [entry['recordingId'] for entry in queue] == [youtube_only, local_only, dual, dual]
            assert queue[1]['localId'] == sources[local_only]['local']['local_id']
            assert queue[2]['localId'] == sources[dual]['local']['local_id']
            assert queue[3]['videoId'] == sources[dual]['youtube']['video_id']
