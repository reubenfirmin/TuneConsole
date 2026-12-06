"""Opt-in launch checks using an actual saved Mix Tape and private workers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import threading
import time

from fastapi.testclient import TestClient

from tests.conftest import FakeClient, _track
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


def test_actual_mix_dispatches_before_complete_save_and_native_publication(managed_library, monkeypatch):
    store = Store(managed_library)
    with closing(store.conn):
        store.init_schema()
        account = store.accounts.get_master_account().id
        provider = FakeClient()
        monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
        app = create_app(store, lambda: {account: provider}, background_work=False)
        with TestClient(app, base_url='http://127.0.0.1') as client:
            ctx = app.state.ctx
            chosen = None
            for playlist in sorted(store.playlists.get_playlists(), key=lambda row: row.id, reverse=True):
                saved = store.playlists.device_playlist(playlist.id)
                if not saved['device_generated'] or playlist.title.startswith('Radio Session'):
                    continue
                tracks = store.charts.playlist_tracks_detail(playlist.id)
                if len(tracks) > 1 and tracks[0].get('video_id'):
                    # Replay the saved selection with today's source policy;
                    # its historical offer's version preview is no longer live.
                    chosen = {'tracks': [dict(track) for track in tracks], 'recipe': 'null'}
                    break
            assert chosen, 'The private actual library must contain a saved Mix Tape'
            for track in chosen['tracks']:
                if video := track.get('video_id'):
                    provider._catalog[video] = _track(video, track['title'], track['artist'])
            seed = client.post('/home/generate/seed', json={'tracks': chosen['tracks']}).json()
            assert seed['ok'] and seed['entry']['source'] == 'youtube'
            saving, publish = threading.Event(), threading.Event()
            save_release, publish_release = threading.Event(), threading.Event()
            commands = ctx.generated_playlists()
            save, create = commands.save_playlist, provider.create_playlist

            def held_save(*args, **kwargs):
                saving.set()
                assert save_release.wait(15)
                return save(*args, **kwargs)

            def held_publish(*args, **kwargs):
                publish.set()
                assert publish_release.wait(15)
                return create(*args, **kwargs)

            monkeypatch.setattr(commands, 'save_playlist', held_save)
            monkeypatch.setattr(ctx, 'generated_playlists', lambda: commands)
            monkeypatch.setattr(provider, 'create_playlist', held_publish)
            frames = []
            monkeypatch.setattr(ctx.bridge, '_queue_control', frames.append)
            with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}):
                played = client.post('/play', json={'mixed': True, 'generated': True,
                    'url': 'https://music.youtube.com/watch?v=' + seed['entry']['videoId']}).json()
                assert played['ok'] and len(frames) == 1 and frames[0]['type'] == 'navigate'
                assert frames[0]['playbackId'] == played['playback_id']
                with ThreadPoolExecutor(1) as pool:
                    future = pool.submit(client.post, '/home/generate', data={
                        'name': 'Private asynchronous launch check', 'mix_card': '1',
                        'launch_id': 'private-actual-async-launch', 'seed_playback_id': played['playback_id'],
                        'tracks': json.dumps(chosen['tracks']), 'recipe': chosen['recipe'],
                    }, headers={'HX-Request': 'true'})
                    try:
                        assert saving.wait(10) and not future.done()
                        assert ctx.work.submit(lambda: 'available').result(3) == 'available'
                        assert not provider.created
                        save_release.set()
                        response = future.result(15)
                        assert response.status_code == 200
                        assert response.json().get('entries'), response.text
                        entries = response.json()['entries']
                        assert len(entries) > 1 and entries[0]['videoId'] == seed['entry']['videoId']
                        assert publish.wait(10) and not provider.created
                        assert ctx.work.submit(lambda: 'available').result(3) == 'available'
                    finally:
                        save_release.set()
                        publish_release.set()
                playlist = entries[0]['playlistId']
                expected = [entry['videoId'] for entry in entries if entry['source'] == 'youtube']
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    state = store.playlists.mirror_state(playlist)
                    if state['mirror_baseline'] and not state['mirror_attempt']:
                        break
                    time.sleep(.05)
                else:
                    raise AssertionError('Private native publication did not complete')
                assert len(provider.created) == 1
                remote = state['provider_playlist_id']
                assert [track['videoId'] for track in provider._tracks[remote]] == expected
                assert [row['recording_id'] for row in store.playlists.device_playlist(playlist)['entries']] == [
                    entry['recordingId'] for entry in entries]
                assert sum(frame['type'] == 'navigate' for frame in frames) == 1
                assert any(frame.get('videoIds') == expected and frame['seedPlayback']['playbackId'] ==
                           played['playback_id'] for frame in frames if frame['type'] == 'radio-session')
