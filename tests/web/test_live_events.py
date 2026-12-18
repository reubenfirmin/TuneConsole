"""Ordered playback and On Air snapshots over /live/ws."""
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from yt_playlist.core.bridge import Bridge
from yt_playlist.web.app import create_app
from yt_playlist.web.live_events import LiveEvents, build


def _minimal_app(bridge, live):
    app = FastAPI()
    bridge.add_listener(live.bridge_changed)
    app.include_router(build(SimpleNamespace(bridge=bridge, live_events=live)))
    return app


@pytest.mark.parametrize('headers', [
    {'host': 'evil.example:8080'},
    {'host': 'localhost:8080', 'origin': 'https://evil.example'},
])
def test_live_ws_rejects_non_local_host_and_origin(headers):
    bridge = Bridge()
    client = TestClient(_minimal_app(bridge, LiveEvents(bridge=bridge)))
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect('/live/ws', headers=headers):
            pass
    assert exc.value.code == 1008


def playback(ws):
    frame = ws.receive_json()
    assert frame['type'] == 'playback'
    return frame['state']


def test_live_ws_pushes_changes_and_skips_routine_heartbeats():
    now = [100.0]
    bridge = Bridge()
    live = LiveEvents(bridge=bridge, monotonic=lambda: now[0])
    client = TestClient(_minimal_app(bridge, live), base_url='http://localhost')
    with client.websocket_connect('ws://localhost/live/ws') as ws:
        assert playback(ws)['now_playing'] is None
        track = dict(video_id='vid-a', paused=False, position=10, output_ready=True)
        bridge.observe_player(track, seen_at=now[0])
        assert playback(ws)['now_playing']['video_id'] == 'vid-a'
        bridge.observe_player({**track, 'correcting_queue': True}, seen_at=now[0])
        assert playback(ws)['now_playing']['correcting_queue']
        bridge.observe_player(track, seen_at=now[0])
        assert 'correcting_queue' not in playback(ws)['now_playing']
        now[0] += 5
        bridge.observe_player({**track, 'position': 15}, seen_at=now[0])
        bridge.touch_now_playing(seen_at=now[0])
        assert not next(iter(live._clients)).pending
        bridge.observe_player({**track, 'position': 50}, seen_at=now[0])
        assert playback(ws)['now_playing']['position'] == 50
        bridge.observe_player({**track, 'paused': True}, seen_at=now[0])
        assert playback(ws)['now_playing']['paused']
        bridge.observe_player({**track, 'paused': True, 'position': 11}, seen_at=now[0])
        assert playback(ws)['now_playing']['position'] == 11
        bridge.observe_player({**track, 'paused': True, 'thumbnail': 'https://a'}, seen_at=now[0])
        assert playback(ws)['now_playing']['thumbnail'] == 'https://a'
        for healthy in (False, True):
            bridge.update_sensor_health({'healthy': healthy})
            assert playback(ws)['sensor_health']['healthy'] is healthy
        bridge.clear_players()
        assert playback(ws)['now_playing'] is None


def test_live_ws_radio_subscription_and_reconnect(store):
    bridge = Bridge()
    app = create_app(store, lambda: {}, bridge=bridge, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        for video in ('first', 'second'):
            bridge.observe_player({'video_id': video, 'paused': False})
            with client.websocket_connect('ws://localhost/live/ws') as ws:
                assert playback(ws)['now_playing']['video_id'] == video
                ctx.live_events.notify('radio')
                assert not next(iter(ctx.live_events._clients)).pending
                ws.send_json({'type': 'subscribe', 'radio': True})
                assert ws.receive_json() == {'type': 'radio', 'state': client.get('/radio/status').json()}
                ctx.radio.used_seed_menu = video
                ctx.live_events.notify('radio')
                assert ws.receive_json()['state']['used_seed_menu'] == video
                ws.send_json({'type': 'subscribe', 'radio': False})
                deadline = time.monotonic() + 2
                while any(c.radio for c in ctx.live_events._clients) and time.monotonic() < deadline:
                    time.sleep(0.005)
                ctx.live_events.notify('radio')
                bridge.clear_players()
                assert playback(ws)['now_playing'] is None


def test_live_ws_delivers_changes_during_snapshot(store, monkeypatch):
    app = create_app(store, dict, background_work=False)
    ctx = app.state.ctx
    started, release = threading.Event(), threading.Event()
    state = {'active': True, 'menu_id': 'initial'}

    def read():
        result = state.copy()
        started.set()
        assert release.wait(3)
        return result

    with TestClient(app, base_url='http://localhost') as client, client.websocket_connect('ws://localhost/live/ws') as ws:
        playback(ws)
        monkeypatch.setattr(ctx.radio, 'state', read)
        monkeypatch.setattr(ctx.radio, 'prepare', lambda: None)
        ws.send_json({'type': 'subscribe', 'radio': True})
        assert started.wait(3)
        state.update(menu_id='regenerated')
        ctx.live_events.notify('radio')
        release.set()
        assert ws.receive_json()['state']['menu_id'] == 'initial'
        assert ws.receive_json()['state']['menu_id'] == 'regenerated'


def test_live_ws_pushes_on_now_playing_expiry():
    now = [10.0]
    bridge = Bridge()
    live = LiveEvents(bridge=bridge, monotonic=lambda: now[0], expiry_s=0.15)
    client = TestClient(_minimal_app(bridge, live), base_url='http://localhost')
    with client.websocket_connect('ws://localhost/live/ws') as ws:
        assert playback(ws)['now_playing'] is None
        bridge.observe_player({'video_id': 'expiring', 'paused': False, 'position': 5.0}, seen_at=now[0])
        assert playback(ws)['now_playing']['position'] == 5
        now[0] += 0.25
        assert playback(ws)['now_playing'] is None
        assert bridge.now_playing is None


def test_live_ws_end_survives_reconnect():
    bridge = Bridge()
    live = LiveEvents(bridge=bridge)
    client = TestClient(_minimal_app(bridge, live), base_url='http://localhost')
    bridge._mixed_playback = ('vid-a', 'id')
    with client.websocket_connect('ws://localhost/live/ws') as ws:
        assert playback(ws)['last_end'] is None
        bridge.track_ended('vid-a', 'id')
        assert playback(ws)['last_end']['playback_id'] == 'id'
    with client.websocket_connect('ws://localhost/live/ws') as ws:
        assert playback(ws)['last_end']['playback_id'] == 'id'


def test_live_ws_closes_cleanly_on_app_shutdown_and_reopens(store):
    bridge = Bridge()
    app = create_app(store, lambda: {}, bridge=bridge, background_work=False)
    live = app.state.ctx.live_events
    connected = threading.Event()
    with TestClient(app, base_url='http://localhost') as client:
        assert live.bridge_changed in bridge._listeners

        def hold_socket():
            with client.websocket_connect('ws://localhost/live/ws') as ws:
                playback(ws)
                connected.set()
                with pytest.raises(WebSocketDisconnect):
                    ws.receive_json()

        thread = threading.Thread(target=hold_socket, daemon=True)
        thread.start()
        assert connected.wait(3)
        live.close()
        thread.join(timeout=3)
        assert not thread.is_alive()
    assert live.bridge_changed not in bridge._listeners
    assert live.closed
    with TestClient(app, base_url='http://localhost') as client, client.websocket_connect('ws://localhost/live/ws') as ws:
        assert live.bridge_changed in bridge._listeners
        assert not live.closed
        playback(ws)
        bridge.observe_player({'video_id': 'reopened', 'paused': False})
        assert playback(ws)['now_playing']['video_id'] == 'reopened'


def test_2638_paused_connected_snapshot_uses_longer_expiry_while_playing_expires_at_8s():
    now = [100.0]
    bridge = Bridge()
    live = LiveEvents(bridge=bridge, monotonic=lambda: now[0])

    # Connected & paused keeps its snapshot past 8s (up to 30s).
    bridge.connect(lambda _frame: None, object())
    bridge.observe_player({'video_id': 'paused-v', 'paused': True, 'position': 10.0}, seen_at=now[0])
    now[0] += 18.0
    expired, wait = live.check_expiry()
    assert expired is False and wait > 0 and bridge.now_playing is not None

    now[0] += 13.0
    expired, _wait = live.check_expiry()
    assert expired is True and bridge.now_playing is None

    # Active playback still expires at 8s.
    bridge.observe_player({'video_id': 'playing-v', 'paused': False, 'position': 10.0}, seen_at=now[0])
    now[0] += 9.0
    expired, _wait = live.check_expiry()
    assert expired is True and bridge.now_playing is None
