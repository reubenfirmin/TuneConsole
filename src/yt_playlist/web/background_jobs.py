"""Application maintenance turns registered with the sole worker coordinator."""
from collections import deque
from dataclasses import dataclass
import logging
from threading import RLock
import time

from yt_playlist.core.activity import activity_for
from yt_playlist.core.bridge import BridgeError
from yt_playlist.core import worker_phases
from yt_playlist.core.worker_coordinator import Again, BACKGROUND, EVIDENCE
from yt_playlist.controllers.youtube.playback import QueueDelivery
from yt_playlist.web.native_queue import playback_for
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.integrations.youtube_music import YouTubeMusicUnavailable
from yt_playlist.integrations.youtube_music_errors import PlaylistBrowseShell
from yt_playlist.library.local_music import FOLDER_CHECK_SECONDS
from yt_playlist.controllers.youtube.playlist_deletion import (queued_playlist_deletions,
    unconfirmed_playlist_deletions, run_playlist_delete, reconcile_deletion)
from yt_playlist.composition.sync_composition import commands as sync_commands

logger = logging.getLogger(__name__)
CLEAN_MIRROR_SCAN_INTERVAL_S = 21600.0
JOURNAL_POLL_INTERVAL_S = 30.0
MIRROR_RETRY_COOLDOWN_S = 120.0
MAX_MIRROR_CHANGED_RETRIES = 5
_NON_PROGRESSING_MIRROR_OUTCOMES = frozenset({
    'local_only', 'conflict', 'waiting_for_account', 'pending_recovery',
    'pending_update', 'pending_create', 'pending_handles', 'pending_transfer', 'unreadable_playlist',
})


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
        self._mirror_retry_at: dict[int, float] = {}
        self._mirror_non_progress_runs: dict[int, int] = {}
        self._mirror_changed_runs: dict[int, int] = {}
        self._mirror_lock = RLock()
        self._deletions = None
        self._rechecks = None
        self._playback = None
        self._playback_lock = RLock()
        self._pending_seed_playlists = {}
        self._delivery = None

    def register(self, name, target, interval, *, delay=0, priority=BACKGROUND):
        self._jobs[name] = target, interval, priority
        self.ctx.work.schedule(name, target, interval=interval, delay=delay, priority=priority)

    def wake(self, name, *, playlist_id=None):
        if name == 'playlist mirror':
            with self._mirror_lock:
                if playlist_id is not None:
                    self._mirror_retry_at.pop(playlist_id, None)
                    self._mirror_non_progress_runs.pop(playlist_id, None)
                    self._mirror_changed_runs.pop(playlist_id, None)
                    if playlist_id not in self._mirror_priority:
                        self._mirror_priority.append(playlist_id)
                else:
                    self._mirror_retry_at.clear()
                    self._mirror_non_progress_runs.clear()
                    self._mirror_changed_runs.clear()
                    self._dirty_mirror_cursor = 0
                    self._mirror_cursor = 0
        elif name == 'rating delivery':
            self.ctx.store.choice_capture._deferred_ratings = {}
        if name in self._jobs and self.ctx.work.accepting:
            target, interval, priority = self._jobs[name]
            self.ctx.work.schedule(name, target, interval=interval, priority=priority)

    def start(self, *, full):
        from yt_playlist.composition.spotify_transfer_composition import commands as spotify_commands
        self.register('frontend journal', lambda: self.ctx._apply_frontend(), JOURNAL_POLL_INTERVAL_S, priority=EVIDENCE)
        self.register('observation journal', lambda: self.ctx._apply_observations(), JOURNAL_POLL_INTERVAL_S, priority=EVIDENCE)
        self.register('rating delivery', lambda: self.ctx._deliver_ratings(), JOURNAL_POLL_INTERVAL_S, priority=EVIDENCE)
        self.ctx.work.schedule('Spotify import recovery', spotify_commands(self.ctx).resume)
        self.register('playlist deletion', self._delete, 300)
        self.register('playlist deletion recheck', self._recheck, 300)
        if full:
            with self._mirror_lock:
                self._last_clean_mirror_scan = time.monotonic()
            self.register('library sync', self._sync, 300)
            self.register('playlist mirror', self._mirror, 60, delay=15)
            self.register('release check', self._update, 3600, delay=60)
            self.register('local folders', self._folders, FOLDER_CHECK_SECONDS)

    def _sync(self):
        ctx = self.ctx
        return sync_commands(ctx).tick(configured=ctx.setup is None or ctx.setup.configured,
            connected=ctx.bridge.connected, connection=ctx.bridge.connection_id, max_age_s=86400)

    def _mirror_cooling(self, playlist_id, now_mono):
        retry_at = self._mirror_retry_at.get(playlist_id)
        if retry_at is None:
            return False
        if now_mono < retry_at:
            return True
        self._mirror_retry_at.pop(playlist_id, None)
        return False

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
            now_mono = time.monotonic()
            seen_dirty = set()
            while True:
                dirty_ids = ctx.store.youtube.mirror_batch(dirty_cursor, 1, dirty_only=True)
                if not dirty_ids:
                    break
                candidate = dirty_ids[0]
                if candidate in seen_dirty:
                    break
                seen_dirty.add(candidate)
                with self._mirror_lock:
                    cooling = self._mirror_cooling(candidate, now_mono)
                if not cooling:
                    playlist_id = candidate
                    source = 'dirty'
                    break
                dirty_cursor = candidate
                with self._mirror_lock:
                    self._dirty_mirror_cursor = candidate
            if playlist_id is None:
                with self._mirror_lock:
                    if scan_cursor == 0 and self._last_clean_mirror_scan and (
                            now_mono - self._last_clean_mirror_scan < CLEAN_MIRROR_SCAN_INTERVAL_S):
                        self._dirty_mirror_cursor = 0
                        return
                seen_scan = set()
                while True:
                    ids = ctx.store.youtube.mirror_batch(scan_cursor, 1)
                    if not ids:
                        with self._mirror_lock:
                            self._dirty_mirror_cursor = 0
                            self._mirror_cursor = 0
                            self._last_clean_mirror_scan = time.monotonic()
                        return
                    candidate = ids[0]
                    if candidate in seen_scan:
                        with self._mirror_lock:
                            self._dirty_mirror_cursor = 0
                        return
                    seen_scan.add(candidate)
                    with self._mirror_lock:
                        cooling = self._mirror_cooling(candidate, now_mono)
                    if not cooling:
                        playlist_id = candidate
                        break
                    scan_cursor = candidate
                    with self._mirror_lock:
                        self._mirror_cursor = candidate
        deferred = [None]
        outcome = [None]

        def run():
            try:
                outcome[0] = ctx.store.youtube.reconcile_mirror(
                    playlist_id, ctx.clients() or {}, defer_uncertain=True)
                if outcome[0] in {
                        'confirmed', 'local_only', 'waiting_for_account', 'missing', 'conflict'}:
                    worker_phases.skip_current_record()
            except PlaylistBrowseShell:
                # YouTube returned page metadata without the tracks. Cool down
                # this playlist and let the scan advance to the next one.
                outcome[0] = 'unreadable_playlist'
                playlist = ctx.store.playlists.get_playlist(playlist_id)
                logger.warning(
                    'Playlist mirror received only page metadata for playlist=%s title=%r account=%s remote=%s',
                    playlist_id, playlist.title if playlist else None,
                    playlist.account_id if playlist else None, playlist.provider_playlist_id if playlist else None)
                return {'deferred': True}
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
            result_outcome = outcome[0]
            if result_outcome == 'changed':
                self._mirror_non_progress_runs.pop(playlist_id, None)
                runs = self._mirror_changed_runs.get(playlist_id, 0) + 1
                if runs <= MAX_MIRROR_CHANGED_RETRIES:
                    self._mirror_changed_runs[playlist_id] = runs
                    if playlist_id not in self._mirror_priority:
                        self._mirror_priority.append(playlist_id)
                    return Again(2)
                self._mirror_changed_runs.pop(playlist_id, None)
                self._mirror_retry_at[playlist_id] = time.monotonic() + MIRROR_RETRY_COOLDOWN_S
            else:
                self._mirror_changed_runs.pop(playlist_id, None)
                if result_outcome in _NON_PROGRESSING_MIRROR_OUTCOMES:
                    non_prog = self._mirror_non_progress_runs.get(playlist_id, 0) + 1
                    self._mirror_non_progress_runs[playlist_id] = non_prog
                    cooldown = min(CLEAN_MIRROR_SCAN_INTERVAL_S, MIRROR_RETRY_COOLDOWN_S * (2 ** min(non_prog - 1, 8)))
                    self._mirror_retry_at[playlist_id] = time.monotonic() + cooldown
                else:
                    self._mirror_non_progress_runs.pop(playlist_id, None)
                    self._mirror_retry_at.pop(playlist_id, None)
            if source == 'dirty':
                self._dirty_mirror_cursor = playlist_id
            elif source == 'scan':
                self._mirror_cursor = playlist_id
        return Again(1 if source == 'scan' else 0)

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
            if binding == self._playback:
                return self._playback
            self._delivery = None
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
        def current():
            return (self._playback is binding and self.ctx.bridge.playback_intent_current(binding.intent)
                    and not self._owns_active_on_air(binding.playlist_id))

        def published():
            if live := getattr(self.ctx, 'live_events', None):
                live.notify('playback')
            if (self.ctx.store.youtube.mirror_state(binding.playlist_id) or {}).get('mirror_attempt'):
                self.wake('playlist mirror', playlist_id=binding.playlist_id)

        with self._playback_lock:
            if not current():
                return
            if self._delivery is None:
                self._delivery = QueueDelivery(binding.playlist_id, binding.intent,
                    (binding.video_id, binding.playback_id), current, published, require_seed=True)
            delivery = self._delivery
        playback_for(self.ctx).schedule(delivery)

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
