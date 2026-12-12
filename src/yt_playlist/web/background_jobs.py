"""Application maintenance turns registered with the sole worker coordinator."""
from collections import deque
from dataclasses import dataclass
import logging
from threading import RLock
import time

from yt_playlist.core.activity import activity_for
from yt_playlist.core.bridge import BridgeError
from yt_playlist.core.worker_coordinator import Again, BACKGROUND, INTERACTIVE
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.integrations.youtube_music import YouTubeMusicUnavailable
from yt_playlist.library.local_music import FOLDER_CHECK_SECONDS
from yt_playlist.library.playlist_deletion import (queued_playlist_deletions,
    unconfirmed_playlist_deletions, run_playlist_delete, reconcile_deletion)
from yt_playlist.composition.sync_composition import commands as sync_commands

logger = logging.getLogger(__name__)
CLEAN_MIRROR_SCAN_INTERVAL_S = 1800.0


@dataclass(frozen=True)
class PlaylistPlayback:
    """An explicit application request, never an observed player snapshot."""
    playlist_id: int | None
    video_id: str
    playback_id: str
    intent: int


class BackgroundJobs:
    def __init__(self, ctx):
        self.ctx = ctx
        activity_for(ctx)
        self._jobs = {}
        self._mirror_cursor = 0
        self._dirty_mirror_cursor = 0
        self._last_clean_mirror_scan = 0.0
        self._mirror_priority = deque()
        self._mirror_lock = RLock()
        self._deletions = None
        self._rechecks = None
        self._playback = None
        self._playback_lock = RLock()
        self._pending_seed_playlists = {}
        self._sent_queue = None

    def register(self, name, target, interval, *, delay=0):
        self._jobs[name] = target, interval
        self.ctx.work.schedule(name, target, interval=interval, delay=delay)

    def wake(self, name, *, playlist_id=None):
        if name == 'playlist mirror':
            with self._mirror_lock:
                if playlist_id is not None:
                    if playlist_id not in self._mirror_priority:
                        self._mirror_priority.append(playlist_id)
                else:
                    self._dirty_mirror_cursor = 0
                    self._mirror_cursor = 0
        if name in self._jobs and self.ctx.work.accepting:
            target, interval = self._jobs[name]
            self.ctx.work.schedule(name, target, interval=interval)

    def start(self, *, full):
        from yt_playlist.composition.spotify_transfer_composition import commands as spotify_commands
        self.ctx.work.schedule('Spotify import recovery', spotify_commands(self.ctx).reports.recover)
        self.register('playlist deletion', self._delete, 30)
        self.register('playlist deletion recheck', self._recheck, 30)
        if full:
            self.register('library sync', self._sync, 30)
            self.register('playlist mirror', self._mirror, 30)
            self.register('release check', self._update, 30, delay=30)
            self.register('local folders', self._folders, FOLDER_CHECK_SECONDS)

    def _sync(self):
        ctx = self.ctx
        return sync_commands(ctx).tick(configured=ctx.setup is None or ctx.setup.configured,
            connected=ctx.bridge.connected, connection=ctx.bridge.connection_id, max_age_s=86400)

    def _mirror(self):
        ctx = self.ctx
        source = 'scan'
        with self._mirror_lock:
            playlist_id = self._mirror_priority.popleft() if self._mirror_priority else None
            if playlist_id is not None:
                source = 'priority'
            else:
                dirty_cursor = self._dirty_mirror_cursor
                scan_cursor = self._mirror_cursor
        if playlist_id is None:
            dirty_ids = ctx.store.playlists.repository.mirror_batch(dirty_cursor, 1, dirty_only=True)
            if dirty_ids:
                playlist_id = dirty_ids[0]
                source = 'dirty'
            else:
                with self._mirror_lock:
                    self._dirty_mirror_cursor = 0
                    now = time.monotonic()
                    if scan_cursor == 0 and self._last_clean_mirror_scan and (
                            now - self._last_clean_mirror_scan < CLEAN_MIRROR_SCAN_INTERVAL_S):
                        return
                ids = ctx.store.playlists.repository.mirror_batch(scan_cursor, 1)
                if not ids:
                    with self._mirror_lock:
                        self._mirror_cursor = 0
                        self._last_clean_mirror_scan = time.monotonic()
                    return
                playlist_id = ids[0]
        deferred = [None]
        outcome = [None]

        def run():
            try:
                outcome[0] = ctx.store.playlists.reconcile_mirror(
                    playlist_id, ctx.clients() or {}, defer_uncertain=True)
            except (YouTubeMusicUnavailable, IntegrationUnavailable, BridgeError) as exc:
                deferred[0] = exc
                return {'deferred': True}

        ctx.work.run_worker('playlist_mirror', run)
        if (exc := deferred[0]) is not None:
            retry_at = getattr(exc, 'retry_at', None)
            now = ctx.now_fn() if hasattr(ctx, 'now_fn') else time.time()
            delay = min(300.0, max(1.0, retry_at - now)) if isinstance(retry_at, (int, float)) else 30.0
            logger.info('Playlist mirror deferred for playlist=%s (%s); retrying in %.1fs',
                        playlist_id, exc, delay)
            return Again(delay)
        with self._mirror_lock:
            if outcome[0] == 'changed':
                if playlist_id not in self._mirror_priority:
                    self._mirror_priority.append(playlist_id)
            elif source == 'dirty':
                self._dirty_mirror_cursor = playlist_id
            elif source == 'scan':
                self._mirror_cursor = playlist_id
        return Again(0)

    def _owns_active_on_air(self, playlist_id):
        radio = getattr(self.ctx, 'radio', None)
        session = getattr(radio, 'session', None)
        return bool(session is not None and session.local_id == playlist_id
                    and not session.stop.is_set() and not session.stopped_by_user)

    def playback(self, playlist_id, video_id, playback_id, intent):
        """Retain explicit Play and complete its queue on the shared reader.

        A bare song can subsequently become the first song of a newly saved
        playlist. Retaining the request lets that save bind its queue without
        examining native playback or sending another Play command.
        """
        with self._playback_lock:
            pending_playlist = self._pending_seed_playlists.pop((playback_id, video_id), None)
            if playlist_id is None and pending_playlist is not None:
                playlist_id = pending_playlist
            binding = self.remember(playlist_id, video_id, playback_id, intent)
        if binding is not None and binding.playlist_id is not None and not self._owns_active_on_air(binding.playlist_id):
            self._schedule_playback(binding)

    def bind_seed_playlist(self, playback_id, playlist_id, video_id):
        """Attach a newly saved Mix playlist to its seed playback regardless of arrival order."""
        with self._playback_lock:
            binding = self._playback
            if (binding is not None and binding.playback_id == playback_id
                    and binding.video_id == video_id
                    and self.ctx.bridge.playback_intent_current(binding.intent)):
                self._pending_seed_playlists.pop((playback_id, video_id), None)
                updated = self.remember(playlist_id, video_id, playback_id, binding.intent)
            else:
                while len(self._pending_seed_playlists) >= 16:
                    self._pending_seed_playlists.pop(next(iter(self._pending_seed_playlists)))
                self._pending_seed_playlists[(playback_id, video_id)] = playlist_id
                return
        if updated is not None and not self._owns_active_on_air(playlist_id):
            self._schedule_playback(updated)

    def remember(self, playlist_id, video_id, playback_id, intent):
        """Retain app request admission without dispatching or scheduling work."""
        binding = PlaylistPlayback(playlist_id, video_id, playback_id, intent)
        with self._playback_lock:
            if not self.ctx.bridge.playback_intent_current(intent):
                return
            if binding != self._playback:
                self._sent_queue = None
            self._playback = binding
        return binding

    def requested_playback(self, playback_id, intent):
        """Read the exact explicit Play that an application launch refers to."""
        with self._playback_lock:
            binding = self._playback
            if (binding is not None and binding.playback_id == playback_id
                    and binding.intent == intent and self.ctx.bridge.playback_intent_current(intent)):
                return binding
        return None

    def created(self, playlist_id, track, *, intent=None):
        """Bind only a saved selection matching the retained explicit Play."""
        with self._playback_lock:
            binding = self._playback
        if (binding is None or intent != binding.intent
                or not self.ctx.bridge.playback_intent_current(binding.intent)):
            return
        selected = track.get('videoId') == binding.video_id
        if not selected and track.get('recording_id'):
            selected = self.ctx.store.tracks.recording_for_source(binding.video_id) == track['recording_id']
        if selected:
            self.playback(playlist_id, binding.video_id, binding.playback_id, binding.intent)

    def changed(self, playlist_id):
        """Deliver a local edit only to the playlist explicitly being played."""
        with self._playback_lock:
            binding = self._playback
        if (binding is not None and binding.playlist_id == playlist_id
                and not self._owns_active_on_air(playlist_id)):
            self._schedule_playback(binding)

    def _schedule_playback(self, binding):
        ctx = self.ctx
        playlist_id, video_id, playback_id, intent = (binding.playlist_id, binding.video_id,
                                                       binding.playback_id, binding.intent)
        session = ctx.radio.session
        session = session if session and session.local_id == playlist_id else None

        def current():
            with self._playback_lock:
                retained = self._playback is binding
            return retained and ctx.bridge.playback_intent_current(intent) and (session is None or
                ctx.radio.session is session and not session.stop.is_set() and not session.stopped_by_user)

        def dispatch():
            if not current():
                return
            from yt_playlist.web.native_queue import native_queue_request
            request = native_queue_request(ctx, playlist_id, seed_playback=(video_id, playback_id))
            if not (request and video_id in request.video_ids and ctx.bridge.connected and current()):
                state = (request is not None, bool(request and video_id in request.video_ids),
                         bool(ctx.bridge.connected))
                if getattr(self, '_queue_skip', None) != (playlist_id, state):
                    self._queue_skip = (playlist_id, state)
                    ctx.logger.info('Native queue not sent: playlist=%s provider_ready=%s '
                                    'seed_in_queue=%s connected=%s', playlist_id, *state)
                return
            payload = ctx.radio.playback._payload(request)
            with self._playback_lock:
                if not current() or self._sent_queue == payload:
                    return
                # This is one-way desired queue delivery. A missing reply,
                # native queue snapshot or now-playing event cannot cause
                # a backend command retry. The extension owns execution.
                sent = ctx.bridge.send_control(payload, intent=intent) is not False
                ctx.logger.info('Native queue %s: playlist=%s native=%s songs=%d',
                                'sent' if sent else 'dispatch refused', playlist_id,
                                request.playlist, len(request.video_ids))
                if sent:
                    self._sent_queue = payload

        def turn():
            if not current():
                return
            # One-way: send the saved songs to the extension and the queue
            # command, then finish. No provider read, no confirmation loop and
            # no retry until YouTube agrees; the extension owns all of that.
            published = ctx.store.playlists.publish_membership(playlist_id, ctx.clients() or {})
            dispatch()
            # A seed can already be playing when its saved playlist becomes identifiable.
            if published and current() and (live := getattr(ctx, 'live_events', None)):
                live.notify('playback')
            if published and (ctx.store.playlists.mirror_state(playlist_id) or {}).get('mirror_attempt'):
                self.wake('playlist mirror', playlist_id=playlist_id)
            if not published:
                # Only the provider copy's creation can be missing; retry that
                # write shortly. Nothing here waits for YouTube to agree.
                return Again(2)

        def retry():
            try:
                return turn()
            except Exception:
                ctx.logger.warning('Playback queue reconciliation deferred: playlist=%s', playlist_id, exc_info=True)
                return Again(5) if current() else None

        fast_name = f'playback queue {playlist_id}'
        create_name = f'playback queue create {playlist_id}'

        def fast_turn():
            if not current():
                return
            state = ctx.store.playlists.mirror_state(playlist_id)
            if not state or not state['provider_playlist_id']:
                # Creating a missing provider copy performs a YouTube HTTP write;
                # keep that off INTERACTIVE, but use the parallel BACKGROUND
                # slot so a long serial sync cannot starve playback.
                ctx.work.schedule(create_name, retry, priority=BACKGROUND, parallel=True)
                return
            return retry()

        ctx.work.coordinator.cancel(fast_name)
        ctx.work.coordinator.cancel(create_name)
        ctx.work.schedule(fast_name, fast_turn, priority=INTERACTIVE)

    def _delete(self):
        if self._deletions is None:
            self._deletions = iter(queued_playlist_deletions(self.ctx.store))
        return self._deletion_turn('_deletions', run_playlist_delete)

    def _recheck(self):
        if self._rechecks is None:
            self._rechecks = iter(unconfirmed_playlist_deletions(self.ctx.store))
        return self._deletion_turn('_rechecks', reconcile_deletion)

    def _deletion_turn(self, pending, operation):
        action = next(getattr(self, pending), None)
        if action is None:
            setattr(self, pending, None)
            return
        try:
            self.ctx.work.run_worker('playlist_deletion', operation,
                self.ctx.store, action, self.ctx.clients() or {}, self.ctx.now_fn())
        except Exception:
            self.ctx.logger.warning('Playlist deletion remains pending: %s', action, exc_info=True)
        return Again(0)

    def _update(self):
        try:
            self.ctx.update_checks().tick(self.ctx.now_fn())
        except Exception:
            self.ctx.logger.warning('Release check failed', exc_info=True)

    def _folders(self):
        self.ctx.local_music.check_folders()
        self.ctx.local_music.schedule_identification()
