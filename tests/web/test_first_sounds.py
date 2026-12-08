"""First Sounds extends saved occurrences without receiving playback feedback."""
from types import SimpleNamespace
import threading
from unittest.mock import Mock

import pytest

from tests.store_fixture_support import bounded_consumer_schema
from yt_playlist.composition.store import Store
from yt_playlist.web.first_sounds import FirstSounds


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('house', 'House'),)) as schema:
        yield schema


def setup_stream(store, monkeypatch, *, provider=False):
    account = store.accounts.upsert_account('Main', None, True)
    entries = []
    for i in range(6):
        source = store.tracks.upsert_track(f'v{i}', f'Song {i}', 'Artist',
                                          duration_s=200, available=True)
        recording = store.tracks.recording_for_source(f'v{i}')
        entries.append((source, recording, None))
    pid = store.playlists.create_device_playlist('First sounds', entries[:3], account_id=account)
    # No bridge or RadioPlayback is supplied: even a provider-backed playlist
    # must extend through the ordinary saved queue without receiving a sensor.
    ctx = SimpleNamespace(store=store, now_fn=lambda: 10,
        local_music=SimpleNamespace(catalog={'tracks': {}, 'copies': {}, 'albums': {}}),
        album_commands=lambda: SimpleNamespace(prepare=Mock()),
        background_jobs=SimpleNamespace(changed=Mock()))
    stream = FirstSounds(ctx)
    stream.begin(dict(pid=pid, added=3, new_ytm='PL-first-sounds' if provider else None))
    candidates = list(store.radio_catalog.details([f'v{i}' for i in range(6)]).values())
    monkeypatch.setattr(stream, '_candidates', lambda: candidates)
    return stream, ctx, pid, candidates


@pytest.mark.parametrize('provider', [False, True])
def test_explicit_slot_keeps_three_successors_without_feedback(file_backed_store, monkeypatch, provider):
    stream, ctx, pid, _ = setup_stream(file_backed_store, monkeypatch, provider=provider)
    before = ctx.store.playlists.device_playlist(pid)['entries']
    stream.extend(pid, before[0]['id'])
    saved = ctx.store.playlists.device_playlist(pid)['entries']
    assert [row['primary_video_id'] for row in saved] == ['v0', 'v1', 'v2', 'v3']
    assert saved[:3] == before
    ctx.background_jobs.changed.assert_called_once_with(pid)

    # A repeated explicit slot already has its successors. A later app slot
    # needs one more, independently of any YouTube receipt or observation.
    stream.extend(pid, before[0]['id'])
    assert ctx.background_jobs.changed.call_count == 1
    stream.extend(pid, before[1]['id'])
    assert [row['primary_video_id'] for row in ctx.store.playlists.device_playlist(pid)['entries']] == [
        'v0', 'v1', 'v2', 'v3', 'v4']
    assert ctx.background_jobs.changed.call_count == 2


@pytest.mark.parametrize('reason', ['other-playlist', 'missing-slot', 'stopped', 'paused'])
def test_unrequested_or_stopped_queue_does_not_extend(file_backed_store, monkeypatch, reason):
    stream, ctx, pid, _ = setup_stream(file_backed_store, monkeypatch)
    before = ctx.store.playlists.device_playlist(pid)
    occurrence = before['entries'][0]['id']
    if reason == 'stopped':
        stream.state['stopped'] = True
    elif reason == 'paused':
        monkeypatch.setattr(type(ctx.store), 'activity_paused', property(lambda _: True))
    stream.extend(pid + 1 if reason == 'other-playlist' else pid,
                  occurrence + 1000 if reason == 'missing-slot' else occurrence)
    assert ctx.store.playlists.device_playlist(pid) == before
    ctx.background_jobs.changed.assert_not_called()


def test_reopen_uses_saved_successors_without_replaying_additions(file_backed_store, monkeypatch):
    stream, ctx, pid, candidates = setup_stream(file_backed_store, monkeypatch, provider=True)
    first, second, _ = ctx.store.playlists.device_playlist(pid)['entries']
    stream.extend(pid, first['id'])
    reopened = Store(ctx.store._db_path)
    reopened._bind_repositories()
    try:
        ctx.store = reopened
        resumed = FirstSounds(ctx)
        monkeypatch.setattr(resumed, '_candidates', lambda: candidates)
        resumed.extend(pid, first['id'])
        assert ctx.background_jobs.changed.call_count == 1
        resumed.extend(pid, second['id'])
        assert [row['primary_video_id'] for row in reopened.playlists.device_playlist(pid)['entries']] == [
            'v0', 'v1', 'v2', 'v3', 'v4']
        assert ctx.background_jobs.changed.call_count == 2
    finally:
        reopened.conn.close()


def test_explicit_play_schedules_continuation_off_the_frontend_queue(file_backed_store, monkeypatch):
    from starlette.testclient import TestClient
    from tests.web.test_bridge_route import _library_app, _receive_json, _wait_for
    from yt_playlist.core.bridge import Bridge
    from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN

    stream, _, pid, candidates = setup_stream(file_backed_store, monkeypatch)
    bridge, entered, release = Bridge(), threading.Event(), threading.Event()
    app = _library_app(file_backed_store, bridge=bridge)
    occurrence = file_backed_store.playlists.device_playlist(pid)['entries'][0]['id']

    def slow_candidates():
        entered.set()
        assert release.wait(5), 'First Sounds worker was not released'
        return candidates

    monkeypatch.setattr(stream, '_candidates', slow_candidates)
    with TestClient(app, base_url='http://localhost') as client:
        stream.ctx = app.state.ctx
        app.state.ctx.first_sounds = stream
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
            try:
                result = client.post('/play', json=dict(url='https://music.youtube.com/watch?v=v0',
                    mixed=True, playlistId=pid, occurrenceId=occurrence)).json()
                assert result['ok']
                assert _receive_json(ws)['type'] == 'navigate'
                assert entered.wait(3)
                assert len(file_backed_store.playlists.device_playlist(pid)['entries']) == 3
                slot = dict(playlist_id=pid, occurrence_id=occurrence)
                # The explicit Play and generic queue event can both present
                # this slot; the saved tail makes their scheduling idempotent.
                assert client.post('/playlists/playing-slot', json=slot).json() == {'ok': True}
                assert client.post('/playlists/playing-slot', json=slot).json() == {'ok': True}
                assert client.post('/playlists/playing-slot', json={**slot, 'playlist_id': pid + 1}).json() == {'ok': False}
                # The frontend writer remains available during selection.
                app.state.ctx.work.command(lambda: file_backed_store.settings.set_setting('theme', 'test'))
                assert file_backed_store.settings.get_setting('theme') == 'test'
            finally:
                release.set()
            _wait_for(lambda: len(file_backed_store.playlists.device_playlist(pid)['entries']) == 4)
            # A later app slot extends the same ordinary queue without Play or
            # any YouTube report. Repeating it cannot append twice.
            second = file_backed_store.playlists.device_playlist(pid)['entries'][1]['id']
            slot = dict(playlist_id=pid, occurrence_id=second)
            assert client.post('/playlists/playing-slot', json=slot).json() == {'ok': True}
            assert client.post('/playlists/playing-slot', json=slot).json() == {'ok': True}
            _wait_for(lambda: len(file_backed_store.playlists.device_playlist(pid)['entries']) == 5)
            assert bridge.now_playing is None and not bridge._pending
