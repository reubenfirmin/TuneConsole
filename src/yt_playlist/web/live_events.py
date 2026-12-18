"""Push current playback and On Air state in order on a single UI socket."""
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
from fastapi.encoders import jsonable_encoder
from starlette.concurrency import run_in_threadpool

from yt_playlist.web.routes.bridge import playback_snapshot, record_levels
from yt_playlist.web.routes.radio_session import radio_snapshot

logger = logging.getLogger(__name__)

LOCAL_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})
NOW_PLAYING_EXPIRY_S = 8.0
PAUSED_NOW_PLAYING_EXPIRY_S = 30.0
_SIGNIFICANT_PLAYBACK_KEYS = (
    'video_id', 'paused', 'ended', 'output_ready', 'muted', 'tab_muted',
    'playlist_ytm_id', 'playlist_context', 'queue_item', 'correcting_queue',
    'likeStatus', 'brand_id', 'brand_known', 'title', 'artist', 'thumbnail', 'metadata_verified',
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
        elif cur_pos != prev_pos:
            return True
    return False


@dataclass(eq=False)
class _LiveClient:
    socket: WebSocket
    loop: asyncio.AbstractEventLoop
    wake: asyncio.Event
    radio: bool = False
    maintenance: bool = False
    sync: bool = False
    pending: set[str] = field(default_factory=lambda: {'playback'})
    levels: dict = field(default_factory=dict)
    closed: bool = False


class LiveEvents:
    """Keep one pending snapshot per topic while the socket is sending."""

    def __init__(self, *, bridge=None, monotonic=time.monotonic,
                 expiry_s: float = NOW_PLAYING_EXPIRY_S,
                 paused_expiry_s: float | None = None):
        self._bridge = bridge
        self._monotonic = monotonic
        self._expiry_s = expiry_s
        if paused_expiry_s is None:
            self._paused_expiry_s = (
                max(expiry_s, PAUSED_NOW_PLAYING_EXPIRY_S)
                if expiry_s == NOW_PLAYING_EXPIRY_S else expiry_s
            )
        else:
            self._paused_expiry_s = paused_expiry_s
        self._lock = threading.Lock()
        self._clients: set[_LiveClient] = set()
        self._closed = False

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
                self._clients.add(client)
        return client

    def unregister(self, client: _LiveClient) -> None:
        with self._lock:
            client.closed = True
            self._clients.discard(client)

    def set_radio(self, client: _LiveClient, enabled: bool) -> None:
        with self._lock:
            if self._closed or client.closed or client.radio == enabled:
                return
            client.radio = enabled
            if not enabled:
                client.pending.discard('radio')
                return
            client.pending.add('radio')
        self._wake_client(client.loop, client.wake)

    def set_maintenance(self, client: _LiveClient, enabled: bool) -> None:
        with self._lock:
            if self._closed or client.closed or client.maintenance == enabled:
                return
            client.maintenance = enabled
            if not enabled:
                client.pending.discard('maintenance')
                return
            client.pending.add('maintenance')
        self._wake_client(client.loop, client.wake)

    def set_sync(self, client: _LiveClient, enabled: bool) -> None:
        with self._lock:
            if self._closed or client.closed or client.sync == enabled:
                return
            client.sync = enabled
            if not enabled:
                client.pending.discard('sync')
                return
            client.pending.add('sync')
        self._wake_client(client.loop, client.wake)

    def notify(self, topic: str) -> None:
        if topic not in ('playback', 'radio', 'maintenance', 'sync'):
            return
        targets = []
        with self._lock:
            if self._closed:
                return
            for client in self._clients:
                if client.closed or topic in client.pending:
                    continue
                if topic == 'radio' and not client.radio:
                    continue
                if topic == 'maintenance' and not client.maintenance:
                    continue
                if topic == 'sync' and not client.sync:
                    continue
                client.pending.add(topic)
                targets.append((client.loop, client.wake))
        for loop, wake in targets:
            self._wake_client(loop, wake)

    def playback_levels(self, recording, play_id, bucket_count, levels, base):
        # Slow sockets need the latest value for each heard bucket. A single
        # latest sample would lose earlier buckets while the socket is busy.
        targets = []
        with self._lock:
            for client in self._clients:
                update = client.levels.setdefault((recording, play_id, bucket_count), {'levels': {}})
                if base is not None:
                    update['base'] = base
                for level in levels:
                    update['levels'][level[0]] = level
                if 'playback-levels' not in client.pending:
                    client.pending.add('playback-levels')
                    targets.append((client.loop, client.wake))
        for loop, wake in targets:
            self._wake_client(loop, wake)

    def pop_levels(self, client):
        with self._lock:
            updates, client.levels = client.levels, {}
        return [{**update, 'recording_id': recording, 'play_id': play_id, 'bucket_count': count,
                 'levels': list(update['levels'].values())}
                for (recording, play_id, count), update in updates.items()]

    def bridge_changed(self, kind: str, previous=None, current=None) -> None:
        if kind == 'touch' or (kind == 'observe' and not _is_significant_observation(previous, current)):
            return
        if kind == 'sensor' and previous and current and all(
                previous.get(k) == current.get(k)
                for k in ('healthy', 'recovering', 'ytm_tabs', 'responding_tabs', 'error')):
            return
        self.notify('playback')
        if kind in ('connect', 'disconnect'):
            self.notify('radio')

    def pop_ready(self, client: _LiveClient) -> set[str]:
        with self._lock:
            ready, client.pending = client.pending, set()
            return ready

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
        is_paused = (
            bool(getattr(bridge, 'connected', False))
            and isinstance(playing, dict)
            and playing.get('paused') is not False
        )
        expiry = self._paused_expiry_s if is_paused else self._expiry_s
        remaining = (seen + expiry) - self._monotonic()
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
        sender_done = asyncio.Event()

        def snapshot(topic):
            if topic == 'playback':
                state = playback_snapshot(ctx, monotonic=live._monotonic)
            elif topic == 'maintenance':
                status_fn = getattr(ctx, 'maintenance_status', None)
                state = status_fn() if callable(status_fn) else {
                    'active': False, 'phase': 'idle', 'message': '', 'warning': False,
                    'banner_message': '', 'auth_labels': [],
                }
            elif topic == 'sync':
                from yt_playlist.composition.sync_composition import commands as sync_commands
                job = sync_commands(ctx).current()
                state = {'job_id': job.id if job else None}
            else:
                state = radio_snapshot(ctx)
            return {'type': topic, 'state': jsonable_encoder(state)}

        async def sender():
            try:
                while not client.closed and not live.closed:
                    client.wake.clear()
                    # expire_now_playing() emits 'expire' -> bridge_changed('expire')
                    # which notifies all connected clients once; do not double-notify here.
                    _, wait = live.check_expiry()
                    ready = live.pop_ready(client)
                    if ready:
                        for topic in ready:
                            if topic == 'playback-levels':
                                if updates := live.pop_levels(client):
                                    await socket.send_json({'type': topic, 'state': updates})
                                continue
                            if topic == 'radio' and not client.radio:
                                continue
                            if topic == 'maintenance' and not client.maintenance:
                                continue
                            if topic == 'sync' and not client.sync:
                                continue
                            frame = await run_in_threadpool(snapshot, topic)
                            await socket.send_json(frame)
                        continue
                    try:
                        if wait is None:
                            await client.wake.wait()
                        else:
                            await asyncio.wait_for(client.wake.wait(), timeout=wait)
                    except TimeoutError:
                        continue
            except WebSocketDisconnect:
                pass
            except Exception:
                logger.warning('Failed to send live state', exc_info=True)
                await socket.close(code=1011)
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
                if kind == 'subscribe':
                    if 'radio' in message:
                        live.set_radio(client, bool(message.get('radio')))
                    if 'maintenance' in message:
                        live.set_maintenance(client, bool(message.get('maintenance')))
                    if 'sync' in message:
                        live.set_sync(client, bool(message.get('sync')))
                elif kind == 'playback-levels':
                    await run_in_threadpool(record_levels, ctx, message.get('localId'),
                                            message.get('playId'), message.get('bucketCount'), message.get('levels'))
                elif kind == 'heartbeat':
                    handler = getattr(ctx, 'on_ws_heartbeat', None)
                    if callable(handler):
                        await run_in_threadpool(handler, str(message.get('page') or ''))
        except (WebSocketDisconnect, ValueError, RuntimeError):
            pass
        finally:
            live.unregister(client)
            stop_wait.cancel()
            send_task.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(send_task, stop_wait, return_exceptions=True)

    return router
