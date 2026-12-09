"""Server-to-UI WebSocket notification stream for playback and On Air state.

Clients open a single localhost WebSocket (/live/ws) and receive lightweight
invalidation frames ({"type": "playback"} or {"type": "radio"}) whenever server
state changes, then fetch the authoritative HTTP snapshot. This replaces steady-
state browser polling loops and avoids hidden-tab timer throttling or freezes.
"""
from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from anyio import CancelScope
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

logger = logging.getLogger(__name__)

LOCAL_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})
HEARTBEAT_COALESCE_S = 4.0
NOW_PLAYING_EXPIRY_S = 8.0
_SIGNIFICANT_PLAYBACK_KEYS = (
    'video_id', 'paused', 'ended', 'output_ready', 'muted', 'tab_muted',
    'resume_unverified', 'playlist_ytm_id', 'playlist_context', 'queue_item',
    'likeStatus', 'brand_id', 'brand_known', 'title', 'artist', 'thumbnail',
    'album_browse_id', 'album_context',
    'duration', 'duration_verified', 'playback_id', 'playback_failure',
)


def _is_finite_number(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _is_significant_observation(previous_pair, current_pair) -> bool:
    previous, prev_seen = previous_pair or (None, None)
    current, cur_seen = current_pair or (None, None)
    if previous is None or current is None:
        return previous is not current
    for key in _SIGNIFICANT_PLAYBACK_KEYS:
        if previous.get(key) != current.get(key):
            return True
    prev_pos = previous.get('position')
    cur_pos = current.get('position')
    if _is_finite_number(prev_pos) != _is_finite_number(cur_pos):
        return True
    if _is_finite_number(prev_pos) and _is_finite_number(cur_pos):
        if previous.get('paused') is False and prev_seen is not None and cur_seen is not None:
            expected = prev_pos + max(0.0, cur_seen - prev_seen)
            if abs(cur_pos - expected) > 2.0:
                return True
        elif abs(cur_pos - prev_pos) > 2.0:
            return True
    return False


@dataclass(eq=False)
class _LiveClient:
    socket: WebSocket
    loop: asyncio.AbstractEventLoop
    wake: asyncio.Event
    radio: bool = False
    pending: dict[str, bool] = field(default_factory=dict)
    control: list[dict] = field(default_factory=list)
    closed: bool = False


class LiveEvents:
    """Thread-safe invalidation fan-out for connected UI WebSockets."""

    def __init__(self, *, bridge=None, monotonic=time.monotonic,
                 coalesce_s: float = HEARTBEAT_COALESCE_S,
                 expiry_s: float = NOW_PLAYING_EXPIRY_S):
        self._bridge = bridge
        self._monotonic = monotonic
        self._coalesce_s = coalesce_s
        self._expiry_s = expiry_s
        self._lock = threading.Lock()
        self._clients: set[_LiveClient] = set()
        self._versions: dict[str, int] = {'playback': 0, 'radio': 0}
        self._closed = False

    def version(self, topic: str) -> int:
        with self._lock:
            return self._versions.get(topic, 0)

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def register(self, socket: WebSocket, loop: asyncio.AbstractEventLoop) -> _LiveClient:
        client = _LiveClient(socket=socket, loop=loop, wake=asyncio.Event())
        with self._lock:
            if self._closed:
                client.closed = True
            else:
                client.control.append({'type': 'hello', 'playback': self._versions['playback']})
                self._clients.add(client)
        return client

    def unregister(self, client: _LiveClient) -> None:
        with self._lock:
            client.closed = True
            self._clients.discard(client)

    def set_radio(self, client: _LiveClient, enabled: bool) -> None:
        wake_target = None
        with self._lock:
            if self._closed or client.closed:
                return
            client.radio = bool(enabled)
            if client.radio:
                client.control.append({'type': 'subscribed', 'radio': self._versions['radio']})
                wake_target = (client.loop, client.wake)
            else:
                client.pending.pop('radio', None)
        if wake_target is not None:
            self._wake_client(*wake_target)

    def sync_client(self, client: _LiveClient) -> None:
        wake_target = None
        with self._lock:
            if self._closed or client.closed:
                return
            client.pending['playback'] = True
            if client.radio:
                client.pending['radio'] = True
            wake_target = (client.loop, client.wake)
        if wake_target is not None:
            self._wake_client(*wake_target)

    def notify(self, topic: str, *, immediate: bool = False) -> None:
        if topic not in ('playback', 'radio'):
            return
        targets = []
        with self._lock:
            if self._closed:
                return
            self._versions[topic] = self._versions.get(topic, 0) + 1
            for client in self._clients:
                if client.closed:
                    continue
                if topic == 'radio' and not client.radio:
                    continue
                client.pending[topic] = client.pending.get(topic, False) or immediate
                targets.append((client.loop, client.wake))
        for loop, wake in targets:
            self._wake_client(loop, wake)

    def bridge_changed(self, kind: str, previous=None, current=None) -> None:
        if kind == 'observe':
            immediate = _is_significant_observation(previous, current)
            self.notify('playback', immediate=immediate)
            return
        if kind == 'touch':
            self.notify('playback', immediate=False)
            return
        if kind == 'sensor':
            immediate = (
                previous is None
                or current is None
                or any(previous.get(k) != current.get(k)
                       for k in ('healthy', 'recovering', 'ytm_tabs', 'responding_tabs', 'error'))
            )
            self.notify('playback', immediate=immediate)
            return
        self.notify('playback', immediate=True)

    def pop_ready(self, client: _LiveClient, last_sent: dict[str, float]) -> tuple[list[dict], list[str], float | None]:
        now = self._monotonic()
        control = []
        ready = []
        next_delay = None
        with self._lock:
            if self._closed or client.closed:
                return [], [], None
            if client.control:
                control, client.control = client.control, []
            for topic, immediate in list(client.pending.items()):
                elapsed = now - last_sent.get(topic, -1e9)
                if immediate or elapsed >= self._coalesce_s:
                    ready.append(topic)
                    del client.pending[topic]
                else:
                    remaining = max(0.05, self._coalesce_s - elapsed)
                    next_delay = remaining if next_delay is None else min(next_delay, remaining)
        return control, ready, next_delay

    def check_expiry(self) -> tuple[bool, float | None]:
        """Expire stale bridge.now_playing if untouched past expiry_s; return (expired, next_wait)."""
        bridge = self._bridge
        if bridge is None:
            return False, None
        if hasattr(bridge, 'player_snapshot'):
            playing, seen, *_ = bridge.player_snapshot()
        else:
            playing = bridge.now_playing
            seen = getattr(bridge, 'now_playing_seen_at', None)
        if playing is None or seen is None:
            return False, None
        remaining = (seen + self._expiry_s) - self._monotonic()
        if remaining <= 0:
            expired = (bridge.expire_now_playing(seen)
                       if hasattr(bridge, 'expire_now_playing') else False)
            return expired, None
        return False, max(0.05, remaining + 0.05)

    def open(self) -> None:
        with self._lock:
            self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            targets = []
            for client in self._clients:
                client.closed = True
                targets.append((client.loop, client.wake))
        for loop, wake in targets:
            self._wake_client(loop, wake)

    @staticmethod
    def _wake_client(loop: asyncio.AbstractEventLoop, wake: asyncio.Event) -> None:
        try:
            loop.call_soon_threadsafe(wake.set)
        except RuntimeError:
            pass


def _allowed_websocket(socket: WebSocket, allowed_hosts) -> bool:
    host = socket.headers.get('host', '')
    origin = socket.headers.get('origin')
    try:
        parsed_host = urlsplit('http://' + host) if host else None
        if parsed_host is not None:
            _ = parsed_host.port
        hostname = parsed_host.hostname if parsed_host and parsed_host.netloc == host else None
        origin_host = urlsplit(origin).hostname if origin else None
    except ValueError:
        return False
    return hostname in allowed_hosts and (not origin or origin_host in allowed_hosts)


def build(ctx, *, allowed_hosts=LOCAL_HOSTS) -> APIRouter:
    router = APIRouter()
    allowed = frozenset(allowed_hosts)

    @router.websocket('/live/ws')
    async def live_socket(socket: WebSocket):
        if not _allowed_websocket(socket, allowed):
            await socket.close(code=1008)
            return
        live = getattr(ctx, 'live_events', None)
        if live is None or live.closed:
            await socket.close(code=1001)
            return
        await socket.accept()
        loop = asyncio.get_running_loop()
        client = live.register(socket, loop)
        if client.closed:
            await socket.close(code=1001)
            return
        last_sent: dict[str, float] = {}

        sender_done = asyncio.Event()

        async def sender():
            try:
                while not client.closed and not live.closed:
                    client.wake.clear()
                    # expire_now_playing() emits 'expire' -> bridge_changed('expire')
                    # which notifies all connected clients once; do not double-notify here.
                    _, expiry_wait = live.check_expiry()
                    control, ready, coalesce_wait = live.pop_ready(client, last_sent)
                    if control or ready:
                        for frame in control:
                            await socket.send_json(frame)
                        now = live._monotonic()
                        for topic in ready:
                            await socket.send_json({'type': topic})
                            last_sent[topic] = now
                        continue
                    wait = coalesce_wait
                    if expiry_wait is not None:
                        wait = expiry_wait if wait is None else min(wait, expiry_wait)
                    try:
                        if wait is None:
                            await client.wake.wait()
                        else:
                            await asyncio.wait_for(client.wake.wait(), timeout=wait)
                    except TimeoutError:
                        continue
            except (WebSocketDisconnect, RuntimeError):
                pass
            finally:
                sender_done.set()
                if live.closed:
                    try:
                        await socket.close(code=1001)
                    except Exception:
                        pass

        send_task = asyncio.create_task(sender())
        stop_wait = asyncio.create_task(sender_done.wait())
        try:
            while not client.closed and not live.closed and not sender_done.is_set():
                recv_task = asyncio.create_task(socket.receive_json())
                done, _ = await asyncio.wait(
                    {recv_task, stop_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if recv_task not in done:
                    recv_task.cancel()
                    with CancelScope(shield=True):
                        await asyncio.gather(recv_task, return_exceptions=True)
                    break
                message = recv_task.result()
                if not isinstance(message, dict):
                    continue
                kind = message.get('type')
                if kind == 'subscribe' and 'radio' in message:
                    live.set_radio(client, bool(message.get('radio')))
                elif kind == 'sync':
                    live.sync_client(client)
        except (WebSocketDisconnect, ValueError, RuntimeError):
            pass
        finally:
            live.unregister(client)
            stop_wait.cancel()
            send_task.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(send_task, stop_wait, return_exceptions=True)

    return router
