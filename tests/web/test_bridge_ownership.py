"""Exercise overlapping lifetimes through the WebSocket route, on one event loop."""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import Mock

from anyio import CancelScope
import pytest
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from yt_playlist.core.bridge import Bridge, BridgeError
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN, build
from tests.repository_mock_support import no_database


class Socket:
    headers = {"origin": EXTENSION_ORIGIN}

    def __init__(self):
        self.incoming = asyncio.Queue()
        self.waiting = asyncio.Event()
        self.application_state = WebSocketState.CONNECTING

    async def accept(self):
        self.application_state = WebSocketState.CONNECTED

    async def send_json(self, frame):
        pass

    async def receive_json(self):
        self.waiting.set()
        frame = await self.incoming.get()
        if frame is None:
            raise WebSocketDisconnect()
        return frame


def handler(bridge, retire, *, connection=None):
    observations = SimpleNamespace(
        connection=connection or (lambda: None),
        receive=lambda kind, body, now: None,
        retire=retire,
    )
    router = build(SimpleNamespace(bridge=bridge, store=None, radio=None), observations=observations)
    return next(route.endpoint for route in router.routes if route.path == "/bridge/ws")


async def connect(endpoint):
    socket = Socket()
    task = asyncio.create_task(endpoint(socket))
    await asyncio.wait_for(socket.waiting.wait(), 2)
    return socket, task


async def deliver(socket, frame):
    socket.waiting.clear()
    socket.incoming.put_nowait(frame)
    await asyncio.wait_for(socket.waiting.wait(), 2)


@pytest.mark.usefixtures('no_database')
def test_resource_accepts_observation_capability_without_context_or_storage(monkeypatch):
    from yt_playlist.web.context import Ctx

    def forbidden(*args, **kwargs):
        pytest.fail('An injected resource must not compose a replacement controller')

    monkeypatch.setattr(Ctx, 'bridge_observations', forbidden)
    observations = Mock(spec_set=['connection', 'receive', 'retire'])

    async def scenario():
        bridge = Bridge()
        router = build(SimpleNamespace(bridge=bridge), observations=observations)
        endpoint = next(route.endpoint for route in router.routes if route.path == '/bridge/ws')
        socket, task = await connect(endpoint)
        observations.connection.assert_called_once_with()
        frame = {'type': 'now-heartbeat', 'title': 'Song', 'videoId': 'v1', 'playlist': 'PL1'}
        await deliver(socket, frame)
        socket.incoming.put_nowait(None)
        await asyncio.wait_for(task, 2)
        observations.retire.assert_called_once_with()
        assert not bridge.connected

    asyncio.run(scenario())


@pytest.mark.parametrize("stale", [
    {"type": "now-heartbeat", "title": "Old song", "videoId": "old"},
    {"type": "play", "title": "Old song", "videoId": "old"},
    {"type": "sensor-health", "healthy": False},
    {"type": "pevent", "kind": "bye"},
    {"type": "pevent", "kind": "state", "state": "paused", "videoId": "new"},
    {"id": 999, "status": 200, "body": "stale", "timeZone": "Old/Zone"},
    None,
])
def test_superseded_socket_cannot_publish_or_suspend_replacement(stale):
    async def scenario():
        bridge, suspensions = Bridge(), []
        endpoint = handler(bridge, lambda: suspensions.append(True))
        a, task_a = await connect(endpoint)
        b, task_b = await connect(endpoint)
        await deliver(b, {"type": "now-heartbeat", "title": "New song", "videoId": "new",
                          "playlist": "PLnew", "paused": False})
        await deliver(b, {"type": "sensor-health", "healthy": True})
        snapshot = (dict(bridge.now_playing), bridge.now_playing_seen_at, dict(bridge.sensor_health))
        from concurrent.futures import Future
        pending = Future()
        bridge._pending[999] = pending
        a.incoming.put_nowait(stale)
        await asyncio.wait_for(task_a, 2)
        assert bridge.connected
        assert (bridge.now_playing, bridge.now_playing_seen_at, bridge.sensor_health) == snapshot
        assert not suspensions and not pending.done() and bridge.source_timezone is None
        b.incoming.put_nowait(None)
        await asyncio.wait_for(task_b, 2)
        assert not bridge.connected
        assert bridge.now_playing is bridge.now_playing_seen_at is bridge.sensor_health is None
        assert len(suspensions) == 1
        with pytest.raises(BridgeError, match="disconnected"):
            pending.result()

    asyncio.run(scenario())


def test_replacement_waits_for_current_socket_radio_suspension():
    async def scenario():
        bridge = Bridge()
        started, release = threading.Event(), threading.Event()

        def suspend():
            started.set()
            assert release.wait(2)

        endpoint = handler(bridge, suspend)
        a, task_a = await connect(endpoint)
        a.incoming.put_nowait(None)
        try:
            assert await asyncio.to_thread(started.wait, 2)
            b = Socket()
            task_b = asyncio.create_task(endpoint(b))
            await asyncio.sleep(0)
            assert not bridge.connected and not b.waiting.is_set()
        finally:
            release.set()
        await asyncio.wait_for(task_a, 2)
        await asyncio.wait_for(b.waiting.wait(), 2)
        assert bridge.connected
        await deliver(b, {"type": "now-heartbeat", "title": "New song", "videoId": "new"})
        assert bridge.now_playing["video_id"] == "new"
        b.incoming.put_nowait(None)
        await asyncio.wait_for(task_b, 2)

    asyncio.run(scenario())


def test_cancelled_socket_finishes_radio_suspension():
    async def scenario():
        bridge, suspensions = Bridge(), []
        endpoint = handler(bridge, lambda: suspensions.append(True))

        class CancelledSocket(Socket):
            async def receive_json(self):
                # TestClient cancels the socket's scope when its context exits.
                scope.cancel()
                raise WebSocketDisconnect()

        with CancelScope() as scope:
            await endpoint(CancelledSocket())
        assert not bridge.connected
        assert suspensions == [True]

    asyncio.run(scenario())


def test_cancellation_while_receiving_retires_socket_and_joins_transport_tasks():
    async def scenario():
        bridge, suspensions = Bridge(), []
        endpoint = handler(bridge, lambda: suspensions.append(True))
        socket = Socket()
        baseline = asyncio.all_tasks()

        with CancelScope() as scope:
            async def cancel_when_receiving():
                await socket.waiting.wait()
                scope.cancel()

            cancellation = asyncio.create_task(cancel_when_receiving())
            await endpoint(socket)

        await cancellation
        assert not bridge.connected
        assert suspensions == [True]
        assert not (asyncio.all_tasks() - baseline)

    asyncio.run(scenario())


@pytest.mark.usefixtures('no_database')
def test_slow_history_and_radio_do_not_block_player_updates_or_replies(monkeypatch):
    from yt_playlist.core.activity import activity_for
    from yt_playlist.library import live_plays
    from yt_playlist.web.routes import bridge as routes
    received = []
    writing, ending, release = threading.Event(), threading.Event(), threading.Event()

    def ended(**event):
        ending.set()
        assert release.wait(10)

    async def scenario():
        bridge = Bridge()
        clock = [100]
        ctx = SimpleNamespace(bridge=bridge, store=object(), now_fn=lambda: clock[0],
                              radio=SimpleNamespace(handle_playback_ended=ended))
        monkeypatch.setattr(routes, '_record_connection', lambda ctx: None)

        def observe(ctx, body, now):
            if body['videoId'] == 'first-video':
                writing.set()
                assert release.wait(10)
            received.append((body['videoId'], now))

        monkeypatch.setattr(live_plays, 'handle_play_event', observe)
        endpoint = next(route.endpoint for route in build(ctx).routes if route.path == '/bridge/ws')

        class ReplySocket(Socket):
            async def send_json(self, frame):
                if frame.get('url') == '/provider-read':
                    self.incoming.put_nowait(dict(id=frame['id'], status=200, body='confirmed'))

        socket = ReplySocket()
        task = asyncio.create_task(endpoint(socket))
        try:
            await asyncio.wait_for(socket.waiting.wait(), 1)
            await deliver(socket, dict(type='play', videoId='first-video', title='First', brandKnown=True))
            assert await asyncio.to_thread(writing.wait, 2)
            await deliver(socket, dict(type='playback_ended', videoId='first-video', outputEnded=True))
            assert await asyncio.to_thread(ending.wait, 2)
            clock[0] = 200
            await deliver(socket, dict(type='play', videoId='exact-video', title='Song', brandKnown=True))
            clock[0] = 300
            assert bridge.now_playing['video_id'] == 'exact-video'
            reply = await asyncio.to_thread(bridge.execute, 'GET', '/provider-read', None, 1)
            assert received == []
            assert reply == (200, 'confirmed')
            assert bridge.connected
        finally:
            release.set()
            socket.incoming.put_nowait(None)
            await asyncio.wait_for(task, 2)
            work = activity_for(ctx)
            work.coordinator.shutdown()
            assert work.coordinator.join(5)
        assert received == [('first-video', 100), ('exact-video', 200)]

    asyncio.run(scenario())


@pytest.mark.usefixtures('no_database')
def test_replacement_keeps_admitted_history_in_order_across_a_failed_write(monkeypatch, caplog):
    from yt_playlist.core.activity import activity_for
    from yt_playlist.library import live_plays
    from yt_playlist.web.routes import bridge as routes

    writing, release = threading.Event(), threading.Event()
    saved = []

    def observe(ctx, body, now):
        video = body['videoId']
        if video == 'first':
            writing.set()
            assert release.wait(10)
        if video == 'broken':
            raise OSError('failed test write')
        saved.append(video)

    monkeypatch.setattr(routes, '_record_connection', lambda ctx: None)
    monkeypatch.setattr(live_plays, 'handle_play_event', observe)

    async def scenario():
        ctx = SimpleNamespace(bridge=Bridge(), store=object())
        endpoint = next(route.endpoint for route in build(ctx).routes if route.path == '/bridge/ws')
        first, first_task = await connect(endpoint)
        sockets = [(first, first_task)]
        try:
            await deliver(first, dict(type='play', videoId='first'))
            assert await asyncio.to_thread(writing.wait, 2)
            await deliver(first, dict(type='play', videoId='broken'))
            second, second_task = await connect(endpoint)
            sockets.append((second, second_task))
            first.incoming.put_nowait(None)
            await asyncio.wait_for(first_task, 2)
            await deliver(second, dict(type='play', videoId='last'))
            assert ctx.bridge.now_playing['video_id'] == 'last'
            assert saved == []
        finally:
            release.set()
            for socket, task in sockets:
                if not task.done():
                    socket.incoming.put_nowait(None)
                await asyncio.wait_for(task, 2)
            coordinator = activity_for(ctx).coordinator
            coordinator.shutdown()
            assert coordinator.join(5)
        assert saved == ['first', 'last']
        assert 'failed test write' in caplog.text

    asyncio.run(scenario())


@pytest.mark.parametrize('replacement', [False, True])
def test_failed_send_during_pairing_retires_only_its_socket(monkeypatch, replacement):
    entered, release = threading.Event(), threading.Event()
    pairing_enabled = [True]

    def pairing():
        if not pairing_enabled[0]:
            return
        entered.set()
        assert release.wait(2), 'Pairing was not released'

    async def scenario():
        bridge, suspensions = Bridge(), []
        endpoint = handler(bridge, lambda: suspensions.append(True),
                           connection=lambda: threading.Thread(target=pairing, daemon=True).start())
        incoming = asyncio.Queue()
        incoming.put_nowait({'type': 'websocket.connect'})

        async def send(message):
            if message['type'] == 'websocket.send':
                raise OSError('The extension disconnected during pairing')

        socket = WebSocket({'type': 'websocket', 'headers': [
            (b'origin', EXTENSION_ORIGIN.encode())]}, incoming.get, send)
        task = asyncio.create_task(endpoint(socket))
        next_socket = next_task = None
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            with pytest.raises(WebSocketDisconnect):
                await bridge._send({'ping': 1})
            assert socket.application_state == WebSocketState.DISCONNECTED
            if replacement:
                pairing_enabled[0] = False
                next_socket, next_task = await connect(endpoint)
                await deliver(next_socket, {'type': 'now-heartbeat', 'title': 'New song', 'videoId': 'new'})
        finally:
            release.set()
            await asyncio.wait_for(task, 2)
            if next_task is not None:
                try:
                    assert bridge.connected and bridge.now_playing['video_id'] == 'new'
                    assert not suspensions
                finally:
                    next_socket.incoming.put_nowait(None)
                    await asyncio.wait_for(next_task, 2)
        assert not bridge.connected
        assert suspensions == [True]

    asyncio.run(scenario())
