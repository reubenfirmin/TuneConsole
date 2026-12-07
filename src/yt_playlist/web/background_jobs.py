"""Application maintenance turns registered with the sole worker coordinator."""
from dataclasses import dataclass
from threading import RLock

from yt_playlist.core.activity import activity_for
from yt_playlist.core.worker_coordinator import Again
from yt_playlist.library.local_music import FOLDER_CHECK_SECONDS
from yt_playlist.library.playlist_deletion import (queued_playlist_deletions,
    unconfirmed_playlist_deletions, run_playlist_delete, reconcile_deletion)
from yt_playlist.library.sync_composition import commands as sync_commands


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
        self._deletions = None
        self._rechecks = None
        self._playback = None
        self._playback_lock = RLock()
        self._sent_queue = None

    def register(self, name, target, interval, *, delay=0):
        self._jobs[name] = target, interval
        self.ctx.work.schedule(name, target, interval=interval, delay=delay)

    def wake(self, name):
        if name == 'playlist mirror':
            self._mirror_cursor = 0
        if name in self._jobs and self.ctx.work.accepting:
            target, interval = self._jobs[name]
            self.ctx.work.schedule(name, target, interval=interval)

    def start(self, *, full):
        from yt_playlist.library.spotify_transfer_composition import commands as spotify_commands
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
        ids = ctx.store.playlists.repository.mirror_batch(self._mirror_cursor, 1)
        if not ids:
            self._mirror_cursor = 0
            return
        self._mirror_cursor = ids[0]
        ctx.work.run_worker('playlist_mirror', ctx.store.playlists.reconcile_mirror,
                            ids[0], ctx.clients() or {}, defer_uncertain=True)
        return Again(0)

    def playback(self, playlist_id, video_id, playback_id, intent):
        """Retain explicit Play and complete its queue on the shared reader.

        A bare song can subsequently become the first song of a newly saved
        playlist. Retaining the request lets that save bind its queue without
        examining native playback or sending another Play command.
        """
        binding = self.remember(playlist_id, video_id, playback_id, intent)
        if binding is not None and playlist_id is not None:
            self._schedule_playback(binding)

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
        if binding is not None and binding.playlist_id == playlist_id:
            self._schedule_playback(binding)

    def _schedule_playback(self, binding):
        ctx = self.ctx
        playlist_id, video_id, playback_id, intent = (binding.playlist_id, binding.video_id,
                                                       binding.playback_id, binding.intent)
        session = ctx.radio.session
        session = session if session and session.app_owned and session.local_id == playlist_id else None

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
            if published and (ctx.store.playlists.mirror_state(playlist_id) or {}).get('mirror_attempt'):
                self.wake('playlist mirror')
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

        name = f'playback queue {playlist_id}'
        ctx.work.coordinator.cancel(name)
        ctx.work.schedule(name, retry)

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
        self.ctx.update_checks().tick(self.ctx.now_fn())

    def _folders(self):
        self.ctx.local_music.check_folders()
        self.ctx.local_music.schedule_identification()
