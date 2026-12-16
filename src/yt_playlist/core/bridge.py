"""In-process bridge between the synchronous Python egress and the browser extension.

A worker thread (the sync job) calls execute() and blocks. The frame is sent over the extension's
WebSocket, which lives on the asyncio loop, via run_coroutine_threadsafe. The WS receive loop calls
resolve() when the reply arrives. The credential never passes through here: frames carry only
{method, url, body}; the extension applies auth itself.
"""
import asyncio
import itertools
import logging
import threading
import time
from concurrent.futures import Future, TimeoutError as FuturesTimeout
from contextlib import contextmanager
from urllib.parse import parse_qs

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.worker_coordinator import checkpoint, require_handoff_safe

logger = logging.getLogger(__name__)
PLAYBACK_PRESENCE_S = 8
PLAYBACK_HANDOFF_S = 15


def playback_playlists(bridge):
    """Playlist destinations still in use by the browser player."""
    if bridge is None or not bridge.connected:
        return set()
    active = set(getattr(bridge, 'pending_playlists', tuple)())
    if hasattr(bridge, 'player_snapshot'):
        playing, observed_at, paused, _ = bridge.player_snapshot()
        playing = playing or {}
        paused = paused or {}
    else:
        playing = getattr(bridge, 'now_playing', None) or {}
        observed_at = getattr(bridge, 'now_playing_seen_at', None)
        paused = getattr(bridge, 'resumable_player', None) or {}
    if observed_at is not None and time.monotonic() - observed_at <= PLAYBACK_PRESENCE_S:
        active.add(playing.get('playlist_ytm_id'))
    if paused.get('paused'):
        active.add(paused.get('playlist_ytm_id'))
    return {playlist.removeprefix('RDAMPL') for playlist in active if playlist}


class BridgeError(Exception):
    def __init__(self, message, *, outcome='uncertain'):
        super().__init__(message)
        self.outcome = outcome


class BridgeReply(tuple):
    """Keep the two-value transport API; only Retry-After may cross from headers."""
    def __new__(cls, status, text, headers=None):
        reply = super().__new__(cls, (status, text))
        reply.headers = {}
        if isinstance(headers, dict):
            for key, value in headers.items():
                if (isinstance(key, str) and key.lower() == 'retry-after'
                        and isinstance(value, str) and len(value) <= 256
                        and '\r' not in value and '\n' not in value):
                    reply.headers['Retry-After'] = value
        return reply


class Bridge:
    def __init__(self):
        self._send = None          # async callable(frame) -> None
        self._loop = None          # asyncio loop the sender runs on
        self._conn_id = None       # identifies the current connection; guards stale disconnects
        self._conn_ids = itertools.count(1)
        self._ids = itertools.count(1)
        self._pending: dict[int, Future] = {}
        self._lock = threading.Lock()
        self._playback_intent = 0
        self._playlist_launch = None
        self._playlist_handoff = None
        self.now_playing = None    # {"title", "artist"} pushed by the extension, or None
        self.now_playing_seen_at = None  # monotonic heartbeat; expires stale state after a tab vanishes
        self.resumable_player = None  # last owned player; paused controls survive throttled heartbeats
        self.resumable_player_seen_at = None
        self.last_track_end = None
        self.last_uncertain_end = None
        self._mixed_playback = None
        self._mixed_playback_started_at = None
        self._mixed_output_observed = False
        self._mixed_videos_seen = {}
        self._mixed_playback_requires_token = False
        self._track_end_sequence = itertools.count(1)
        self.sensor_health = None  # latest extension probe of YTM tab/content-script health
        self.source_timezone = None  # browser timezone for YouTube's local-day history shelves
        self._listeners = []

    def add_listener(self, callback) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback) -> None:
        with self._lock:
            self._listeners = [cb for cb in self._listeners if cb != callback]

    def _emit(self, kind: str, previous=None, current=None) -> None:
        with self._lock:
            listeners = tuple(self._listeners)
        for callback in listeners:
            try:
                callback(kind, previous, current)
            except Exception:
                logger.debug("Bridge listener %r failed for %s", callback, kind, exc_info=True)

    @property
    def connected(self) -> bool:
        return self._send is not None

    def observe_player(self, snapshot, *, seen_at=None):
        """Publish presentation, retaining end correlation for local handoffs only.

        Ordinary extension commands are one-way. This sensor state cannot
        complete, retry or prepare a song/playlist command. A YouTube/local
        source transition alone may use it to coordinate audio ownership.
        """
        copied = dict(snapshot)
        timestamp = time.monotonic() if seen_at is None else seen_at
        with self._lock:
            previous = dict(self.now_playing) if self.now_playing is not None else None
            prev_seen = self.now_playing_seen_at
            self.now_playing = copied
            self.now_playing_seen_at = timestamp
            self.resumable_player = dict(copied)
            self.resumable_player_seen_at = timestamp
            resumed = False
            if (self._mixed_playback and copied.get('output_ready')
                    and copied.get('video_id')
                    and (copied.get('playback_id') == self._mixed_playback[1]
                         or (copied.get('video_id') == self._mixed_playback[0]
                             and copied.get('playback_id') is None))):
                self._mixed_output_observed = True
                if (self.last_uncertain_end and not copied.get('paused')
                        and not copied.get('muted') and not copied.get('tab_muted')):
                    self.last_uncertain_end = None
                    resumed = True
        self._emit('resume' if resumed else 'observe', (previous, prev_seen), (copied, timestamp))
        return copied

    def player_snapshot(self):
        """Return immutable copies of current player snapshots under self._lock."""
        with self._lock:
            return (
                dict(self.now_playing) if self.now_playing is not None else None,
                self.now_playing_seen_at,
                dict(self.resumable_player) if self.resumable_player is not None else None,
                self.resumable_player_seen_at,
            )

    def expire_now_playing(self, expected_seen_at):
        """Atomically expire stale now_playing only if no newer observation arrived."""
        expired = False
        with self._lock:
            if self.now_playing_seen_at == expected_seen_at:
                self.now_playing = None
                self.now_playing_seen_at = None
                expired = True
        if expired:
            self._emit('expire')
        return expired

    def touch_now_playing(self, *, seen_at=None):
        timestamp = time.monotonic() if seen_at is None else seen_at
        touched = False
        with self._lock:
            if self.now_playing is not None:
                self.now_playing_seen_at = timestamp
                touched = True
        if touched:
            self._emit('touch')

    def update_sensor_health(self, health: dict, *, clear_resumable: bool = False):
        """Atomically publish sensor_health under self._lock without in-place mutation."""
        copied = dict(health)
        with self._lock:
            previous = dict(self.sensor_health) if self.sensor_health is not None else None
            self.sensor_health = copied
            cleared_resumable = False
            if clear_resumable:
                cleared_resumable = self.resumable_player is not None
                self.resumable_player = None
                self.resumable_player_seen_at = None
        if previous != copied or cleared_resumable:
            self._emit('sensor', previous, copied)

    def clear_players(self):
        with self._lock:
            changed = self.now_playing is not None or self.resumable_player is not None
            self.now_playing = None
            self.now_playing_seen_at = None
            self.resumable_player = None
            self.resumable_player_seen_at = None
        if changed:
            self._emit('clear')

    def update_player_state(self, playback_id, video_id, *, paused, ended=None, seen_at=None):
        """Copy-on-write state update for matching player snapshots under self._lock."""
        changed = False
        with self._lock:
            now = time.monotonic() if seen_at is None else seen_at
            for attr, seen_attr in (('now_playing', 'now_playing_seen_at'),
                                    ('resumable_player', 'resumable_player_seen_at')):
                player = getattr(self, attr)
                if player is None or player.get('playback_id') != playback_id:
                    continue
                nv = player.get('video_id')
                if video_id and nv and video_id != nv:
                    continue
                updated = {**player, 'paused': paused}
                if ended is not None:
                    updated['ended'] = ended
                    if ended:
                        setattr(self, seen_attr, now)
                setattr(self, attr, updated)
                changed = True
        if changed:
            self._emit('state')

    def bye_player(self, playback_id):
        changed = False
        with self._lock:
            if (self.now_playing or {}).get('playback_id') == playback_id:
                self.now_playing = None
                self.now_playing_seen_at = None
                changed = True
            if (self.resumable_player or {}).get('playback_id') == playback_id:
                self.resumable_player = None
                self.resumable_player_seen_at = None
                changed = True
        if changed:
            self._emit('bye')

    def track_ended(self, video_id: str, playback_id):
        if self._record_end(video_id, playback_id):
            self._emit('end')

    def _record_end(self, video_id, playback_id):
        with self._lock:
            # A token identifies the requested occurrence even when YouTube
            # substitutes its YouTube source. It never establishes a catalog association.
            token_matches = bool(video_id and playback_id and self._mixed_playback
                                 and playback_id == self._mixed_playback[1])
            if not token_matches and self._mixed_playback != (video_id, playback_id):
                # Already-running receivers report native output ends without
                # the new navigation token. Require the exact fresh output we
                # dispatched; an explicit different token is always stale.
                playing = self.now_playing or {}
                fresh_output = (playing.get('video_id') == video_id
                                and playing.get('playback_id') is None
                                and playing.get('output_ready')
                                and self.now_playing_seen_at is not None
                                and self._mixed_playback_started_at is not None
                                and self.now_playing_seen_at > self._mixed_playback_started_at)
                if (playback_id is not None or not self._mixed_playback
                        or self._mixed_playback[0] != video_id
                        or not (self._mixed_output_observed or fresh_output)):
                    return
                if self._mixed_playback_requires_token:
                    # An older receiver cannot identify which occurrence of a
                    # repeated YouTube source ended. Let the player recover if output
                    # disappears, but never advance its queue on this packet.
                    self.last_uncertain_end = {
                        'sequence': next(self._track_end_sequence), 'video_id': video_id,
                        'playback_id': self._mixed_playback[1], 'seen_at': time.monotonic(),
                    }
                    logger.debug('ignored tokenless end for repeated mixed YouTube source %s', video_id)
                    return True
                playback_id = self._mixed_playback[1]
            if self.last_track_end and (self.last_track_end['video_id'], self.last_track_end['playback_id']) == (video_id, playback_id):
                return
            self.last_track_end = {'sequence': next(self._track_end_sequence), 'video_id': video_id,
                                   'playback_id': playback_id}
            self.last_uncertain_end = None
            return True

    @property
    def connection_id(self):
        """Changes on reconnect so failed reads can retry before their backoff expires."""
        return self._conn_id

    def connect(self, send_coro_fn, loop) -> int:
        with self._lock:
            self._conn_id = next(self._conn_ids)
            self._send = send_coro_fn
            self._loop = loop
            self.source_timezone = None
            self.sensor_health = None
            conn_id = self._conn_id
        self._emit('connect')
        return conn_id

    def disconnect(self, conn_id: int | None = None) -> bool:
        """Clear presence with the owned transport; report whether teardown was applied."""
        with self._lock:
            if conn_id is not None and conn_id != self._conn_id:
                # A stale/older socket tearing down after a newer one connected must not nuke
                # the current connection.
                return False
            self._send = None
            self._loop = None
            self._conn_id = None
            self.source_timezone = None
            self.now_playing = None
            self.now_playing_seen_at = None
            self.resumable_player = None
            self.resumable_player_seen_at = None
            self._playlist_launch = self._playlist_handoff = None
            self.last_track_end = None
            self.last_uncertain_end = None
            self._mixed_output_observed = False
            self._mixed_videos_seen.clear()
            self.sensor_health = None
            pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(BridgeError("bridge disconnected"))
        self._emit('disconnect')
        return True

    def resolve(self, req_id: int, status: int, text: str, source_timezone=None,
                response_headers=None) -> None:
        with self._lock:
            fut = self._pending.pop(req_id, None)
            if fut is not None:
                self.source_timezone = source_timezone
        if fut is not None and not fut.done():
            fut.set_result(BridgeReply(status, text, response_headers))

    def execute_read(self, method, url, body, timeout=30.0):
        """An IAO-classified disposable read may stop while awaiting its reply."""
        return self.execute(method, url, body, timeout, cancellable=True)

    def execute(self, method: str, url: str, body: dict | None, timeout: float = 30.0,
                *, cancellable=False):
        check_cancellable_work()
        require_handoff_safe()
        with self._lock:
            if self._send is None:
                raise BridgeError("no extension connected", outcome='not-dispatched')
            send, loop = self._send, self._loop
            req_id = next(self._ids)
            fut: Future = Future()
            self._pending[req_id] = fut
        frame = {"id": req_id, "method": method, "url": url, "body": body}
        try:
            sending = asyncio.run_coroutine_threadsafe(send(frame), loop)
        except Exception:
            with self._lock:
                self._pending.pop(req_id, None)
            raise BridgeError('bridge request could not be queued', outcome='not-dispatched') from None

        def sent(result):
            # A coroutine failure used to leave the request waiting its entire
            # timeout. Dispatch may already have occurred, so never replay it.
            if result.cancelled() or result.exception() is not None:
                with self._lock:
                    pending = self._pending.pop(req_id, None)
                if pending is not None and not pending.done():
                    pending.set_exception(BridgeError('bridge request failed to send'))

        sending.add_done_callback(sent)
        try:
            return self._wait(fut, timeout, cancellable=cancellable)
        except FuturesTimeout:
            raise BridgeError(f'bridge request {req_id} timed out after {timeout}s') from None
        finally:
            # Cancellation stops disposable reads promptly. It does not resend
            # anything or assert that an already-dispatched write failed.
            with self._lock:
                self._pending.pop(req_id, None)
    @staticmethod
    def _wait(future, timeout, *, cancellable=False):
        deadline = time.monotonic() + timeout
        while True:
            try:
                return future.result(timeout=max(0, min(.1, deadline - time.monotonic())))
            except FuturesTimeout:
                # Keep the exact dispatched request. A response arriving during
                # an urgent command still belongs to this waiting operation.
                checkpoint()
                if cancellable:
                    check_cancellable_work()
                if future.done():
                    return future.result()
                if time.monotonic() >= deadline:
                    raise

    def begin_playback_intent(self):
        """Reserve playback order when the user starts an operation, before remote work."""
        with self._lock:
            self._playback_intent += 1
            return self._playback_intent

    def playback_intent_current(self, intent):
        with self._lock:
            return intent == self._playback_intent

    def current_playback_intent(self):
        with self._lock:
            return self._playback_intent

    @contextmanager
    def playlist_launch(self, intent):
        """Keep a freshly created destination while its tracks are being saved."""
        def created(playlist, _title):
            with self._lock:
                if intent == self._playback_intent:
                    self._playlist_launch = (intent, playlist)

        try:
            yield created
        finally:
            with self._lock:
                if self._playlist_launch and self._playlist_launch[0] == intent:
                    self._playlist_launch = None

    def pending_playlists(self):
        with self._lock:
            launch, handoff, intent = self._playlist_launch, self._playlist_handoff, self._playback_intent
            result = set()
            if launch and launch[0] == intent:
                result.add(launch[1])
            if handoff and handoff[0] == intent and handoff[2] > time.monotonic() and handoff[1]:
                result.add(handoff[1])
            return result

    def send_control(self, payload: dict, *, intent=None) -> bool:
        """Fire-and-forget: push an unsolicited control frame to the extension (e.g. a navigate
        request). No response is expected, so nothing is registered in _pending."""
        with self._lock:
            # Every retained command belongs to the explicit action that
            # created it. A late queue publication cannot overtake newer Play.
            if intent is not None and intent != self._playback_intent:
                return False
            if payload.get("type") == "navigate":
                if intent is None:
                    self._playback_intent += 1
                    intent = self._playback_intent
            if self._send is None:
                raise BridgeError("no extension connected", outcome='not-dispatched')
            self._queue_control(payload)
            return True

    def _queue_control(self, payload):
        # Called with the intent lock so older handoffs cannot overtake newer Play.
        sending = self._send(payload)
        try:
            future = asyncio.run_coroutine_threadsafe(sending, self._loop)
        except RuntimeError:
            sending.close()
            raise BridgeError('player command could not be queued', outcome='not-dispatched') from None
        def _log_send_error(done):
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                logger.warning('Bridge control send failed: type=%s', payload.get('type'), exc_info=exc)
        future.add_done_callback(_log_send_error)
        if payload.get('type') == 'navigate':
            query = parse_qs((payload.get('url') or '').partition('?')[2].partition('#')[0])
            playlist = (query.get('list') or [None])[0]
            self._playlist_handoff = (self._playback_intent, playlist, time.monotonic() + PLAYBACK_HANDOFF_S)
            playback_id = payload.get('playbackId')
            self._mixed_playback = (query['v'][0], playback_id) if playback_id and query.get('v') else None
            self._mixed_playback_requires_token = bool(
                self._mixed_playback and self._mixed_playback[0] in self._mixed_videos_seen)
            if self._mixed_playback:
                vid = self._mixed_playback[0]
                self._mixed_videos_seen.pop(vid, None)
                self._mixed_videos_seen[vid] = None
                while len(self._mixed_videos_seen) > 512:
                    self._mixed_videos_seen.pop(next(iter(self._mixed_videos_seen)))
            self._mixed_playback_started_at = time.monotonic() if self._mixed_playback else None
            self._mixed_output_observed = False
            self.last_track_end = None
            self.last_uncertain_end = None

    async def request_control(self, payload: dict, timeout: float = 5.0):
        """Await a control acknowledgement while leaving the WebSocket response pump free."""
        with self._control_request(payload) as (sending, reply):
            try:
                await asyncio.wait_for(asyncio.wrap_future(sending), timeout)
                return await asyncio.wait_for(asyncio.wrap_future(reply), timeout)
            except asyncio.TimeoutError:
                raise BridgeError("player command timed out") from None

    def request_control_sync(self, payload: dict, timeout: float = 5.0):
        """Worker-side control wait, outside an asyncio loop or domain lock.

        Never use asyncio.run here: an urgent command serviced while waiting
        may itself need async playback work. The existing WebSocket loop owns
        transport; the coordinator remains a synchronous, interruptible caller.
        """
        with self._control_request(payload) as (sending, reply):
            try:
                self._wait(sending, timeout)
                return self._wait(reply, timeout)
            except FuturesTimeout:
                raise BridgeError("player command timed out") from None

    @contextmanager
    def _control_request(self, payload):
        require_handoff_safe()
        with self._lock:
            if self._send is None:
                raise BridgeError("no extension connected")
            send, loop = self._send, self._loop
            req_id = next(self._ids)
            fut = Future()
            self._pending[req_id] = fut
        try:
            sending = asyncio.run_coroutine_threadsafe(send({**payload, "id": req_id}), loop)
            yield sending, fut
        finally:
            with self._lock:
                self._pending.pop(req_id, None)
