"""Server-to-UI /live/ws push invalidation stream tests (#2412)."""
import threading
import time

from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
import pytest

from yt_playlist.core.bridge import Bridge
from yt_playlist.web.app import create_app
from yt_playlist.web.live_events import LiveEvents, build as build_live_events


def _minimal_app(bridge, live):
    app = FastAPI()
    ctx = type('Ctx', (), {'bridge': bridge, 'live_events': live})()
    app.include_router(build_live_events(ctx))
    return app


def test_live_ws_rejects_non_local_host_and_origin():
    bridge = Bridge()
    live = LiveEvents(bridge=bridge)
    client = TestClient(_minimal_app(bridge, live))

    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect('/live/ws', headers={'host': 'evil.example:8080'}):
            pass
    assert exc.value.code == 1008

    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(
            '/live/ws',
            headers={'host': 'localhost:8080', 'origin': 'https://evil.example'},
        ):
            pass
    assert exc.value.code == 1008


def test_live_ws_pushes_bridge_transitions_and_coalesces_position_ticks():
    now = [100.0]
    bridge = Bridge()
    live = LiveEvents(bridge=bridge, monotonic=lambda: now[0], coalesce_s=4.0, expiry_s=8.0)
    bridge.add_listener(live.bridge_changed)
    client = TestClient(_minimal_app(bridge, live))

    with client.websocket_connect('/live/ws', headers={'host': 'localhost:8080'}) as ws:
        assert ws.receive_json() == {'type': 'hello', 'playback': 0}

        # Track change pushes immediately.
        bridge.observe_player(
            {'video_id': 'vid-a', 'paused': False, 'position': 10.0, 'output_ready': True},
            seen_at=now[0],
        )
        assert ws.receive_json() == {'type': 'playback'}

        # Routine position-only tick within coalesce window is deferred; seek (>2s jump) pushes immediately.
        now[0] += 1.0
        bridge.observe_player(
            {'video_id': 'vid-a', 'paused': False, 'position': 11.0, 'output_ready': True},
            seen_at=now[0],
        )
        now[0] += 1.0
        bridge.observe_player(
            {'video_id': 'vid-a', 'paused': False, 'position': 50.0, 'output_ready': True},
            seen_at=now[0],
        )
        assert ws.receive_json() == {'type': 'playback'}

        # Pause transition pushes immediately.
        now[0] += 0.5
        bridge.observe_player(
            {'video_id': 'vid-a', 'paused': True, 'position': 50.5, 'output_ready': True},
            seen_at=now[0],
        )
        assert ws.receive_json() == {'type': 'playback'}

        # Clearing players pushes immediately.
        bridge.clear_players()
        assert ws.receive_json() == {'type': 'playback'}


def test_live_ws_radio_subscription_and_sync():
    bridge = Bridge()
    live = LiveEvents(bridge=bridge)
    client = TestClient(_minimal_app(bridge, live))

    with client.websocket_connect('/live/ws', headers={'host': 'localhost:8080'}) as ws:
        assert ws.receive_json() == {'type': 'hello', 'playback': 0}

        # Unsubscribed client does not receive radio notifications (but version still advances).
        live.notify('radio', immediate=True)
        ws.send_json({'type': 'sync'})
        assert ws.receive_json() == {'type': 'playback'}

        # Subscribe to radio: server immediately replies with current radio version for handshake reconciliation.
        ws.send_json({'type': 'subscribe', 'radio': True})
        assert ws.receive_json() == {'type': 'subscribed', 'radio': 1}
        live.notify('radio', immediate=True)
        assert ws.receive_json() == {'type': 'radio'}

        # Sync now delivers both playback and radio.
        ws.send_json({'type': 'sync'})
        seen = {ws.receive_json()['type'], ws.receive_json()['type']}
        assert seen == {'playback', 'radio'}

        # Unsubscribing stops radio frames.
        ws.send_json({'type': 'subscribe', 'radio': False})
        deadline = time.monotonic() + 2.0
        while any(c.radio for c in live._clients) and time.monotonic() < deadline:
            time.sleep(0.005)
        live.notify('radio', immediate=True)
        ws.send_json({'type': 'sync'})
        assert ws.receive_json() == {'type': 'playback'}


def test_live_ws_pushes_on_now_playing_expiry():
    now = [10.0]
    bridge = Bridge()
    live = LiveEvents(bridge=bridge, monotonic=lambda: now[0], coalesce_s=4.0, expiry_s=0.15)
    bridge.add_listener(live.bridge_changed)
    client = TestClient(_minimal_app(bridge, live))

    with client.websocket_connect('/live/ws', headers={'host': 'localhost:8080'}) as ws:
        assert ws.receive_json() == {'type': 'hello', 'playback': 0}
        bridge.observe_player({'video_id': 'expiring', 'paused': False, 'position': 5.0}, seen_at=now[0])
        assert ws.receive_json() == {'type': 'playback'}

        # Advance logical clock past expiry_s without sending any new bridge frame.
        now[0] += 0.25
        assert ws.receive_json() == {'type': 'playback'}
        assert bridge.now_playing is None


def test_live_ws_closes_cleanly_on_app_shutdown(store):
    bridge = Bridge()
    app = create_app(store, lambda: {}, bridge=bridge, background_work=False)
    closed_event = threading.Event()
    errors = []

    with TestClient(app, base_url='http://localhost') as client:
        live = app.state.ctx.live_events
        assert live.bridge_changed in bridge._listeners

        def hold_socket():
            try:
                with client.websocket_connect('/live/ws', headers={'host': 'localhost'}) as ws:
                    assert ws.receive_json()['type'] == 'hello'
                    closed_event.set()
                    ws.receive_json()
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=hold_socket, daemon=True)
        thread.start()
        assert closed_event.wait(3)
        live.close()
        thread.join(timeout=3)
        assert not thread.is_alive(), 'WebSocket handler hung after live.close()'

    assert live.bridge_changed not in bridge._listeners


def test_status_endpoints_expose_monotonic_live_versions(store):
    bridge = Bridge()
    app = create_app(store, lambda: {}, bridge=bridge, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        live = app.state.ctx.live_events
        r0 = client.get('/bridge/status')
        assert r0.headers['x-live-version'] == '0'
        s0 = client.get('/radio/status')
        assert s0.headers['x-live-version'] == '0'

        # Notify before WS connects: hello and subscribed report advanced versions so client reconciles.
        bridge.observe_player({'video_id': 'early-v1', 'paused': False}, seen_at=time.monotonic())
        live.notify('radio', immediate=True)
        with client.websocket_connect('/live/ws', headers={'host': 'localhost'}) as ws:
            assert ws.receive_json() == {'type': 'hello', 'playback': 1}
            ws.send_json({'type': 'subscribe', 'radio': True})
            assert ws.receive_json() == {'type': 'subscribed', 'radio': 1}
        assert client.get('/bridge/status').headers['x-live-version'] == '1'
        assert client.get('/radio/status').headers['x-live-version'] == '1'


def test_live_ws_notifies_on_sensor_health_touch_and_thumbnail_metadata():
    now = [100.0]
    bridge = Bridge()
    live = LiveEvents(bridge=bridge, monotonic=lambda: now[0], coalesce_s=4.0, expiry_s=8.0)
    bridge.add_listener(live.bridge_changed)
    client = TestClient(_minimal_app(bridge, live))

    with client.websocket_connect('/live/ws', headers={'host': 'localhost:8080'}) as ws:
        assert ws.receive_json() == {'type': 'hello', 'playback': 0}

        before_health = bridge.sensor_health
        bridge.update_sensor_health({
            'healthy': False, 'recovering': True, 'ytm_tabs': 1,
            'responding_tabs': 0, 'error': 'unresponsive',
        })
        assert before_health is None
        assert ws.receive_json() == {'type': 'playback'}
        v_after_sensor = live.version('playback')

        # Updating sensor health replaces the dict rather than mutating in place.
        snapshot_health = bridge.sensor_health
        bridge.update_sensor_health({
            'healthy': True, 'recovering': False, 'ytm_tabs': 1,
            'responding_tabs': 1, 'error': None,
        })
        assert snapshot_health['healthy'] is False
        assert bridge.sensor_health['healthy'] is True
        assert ws.receive_json() == {'type': 'playback'}
        assert live.version('playback') == v_after_sensor + 1

        # Thumbnail metadata changes push immediately.
        bridge.observe_player(
            {'video_id': 'vid-a', 'paused': False, 'position': 10.0, 'thumbnail': 'https://a'},
            seen_at=now[0],
        )
        assert ws.receive_json() == {'type': 'playback'}
        now[0] += 0.5
        bridge.observe_player(
            {'video_id': 'vid-a', 'paused': False, 'position': 10.5, 'thumbnail': 'https://b'},
            seen_at=now[0],
        )
        assert ws.receive_json() == {'type': 'playback'}

        # touch_now_playing advances playback version cleanly (coalesced).
        v_before_touch = live.version('playback')
        bridge.touch_now_playing()
        assert live.version('playback') == v_before_touch + 1


def test_live_ws_expiry_advances_playback_version_once():
    now = [10.0]
    bridge = Bridge()
    live = LiveEvents(bridge=bridge, monotonic=lambda: now[0], coalesce_s=4.0, expiry_s=0.15)
    bridge.add_listener(live.bridge_changed)
    client = TestClient(_minimal_app(bridge, live))

    with client.websocket_connect('/live/ws', headers={'host': 'localhost:8080'}) as ws:
        assert ws.receive_json() == {'type': 'hello', 'playback': 0}
        bridge.observe_player({'video_id': 'expiring', 'paused': False, 'position': 5.0}, seen_at=now[0])
        assert ws.receive_json() == {'type': 'playback'}
        v_before = live.version('playback')

        now[0] += 0.25
        assert ws.receive_json() == {'type': 'playback'}
        assert bridge.now_playing is None
        assert live.version('playback') == v_before + 1


def test_live_ws_lifespan_reentry_reopens_and_reattaches_listener(store):
    bridge = Bridge()
    app = create_app(store, lambda: {}, bridge=bridge, background_work=False)
    live = app.state.ctx.live_events

    with TestClient(app, base_url='http://localhost'):
        assert live.bridge_changed in bridge._listeners
        assert not live._closed

    assert live.bridge_changed not in bridge._listeners
    assert live._closed

    with TestClient(app, base_url='http://localhost') as client:
        assert live.bridge_changed in bridge._listeners
        assert not live._closed
        with client.websocket_connect('/live/ws', headers={'host': 'localhost'}) as ws:
            hello = ws.receive_json()
            assert hello['type'] == 'hello'
            bridge.observe_player({'video_id': 'reopened', 'paused': False}, seen_at=time.monotonic())
            assert ws.receive_json() == {'type': 'playback'}
