"""Application maintenance turns registered with the sole worker coordinator."""
from yt_playlist.core.worker_coordinator import Again
from yt_playlist.library.local_music import FOLDER_CHECK_SECONDS
from yt_playlist.library.playlist_deletion import (queued_playlist_deletions,
    unconfirmed_playlist_deletions, run_playlist_delete, reconcile_deletion)
from yt_playlist.library.sync_composition import commands as sync_commands


class BackgroundJobs:
    def __init__(self, ctx):
        self.ctx = ctx
        self._jobs = {}
        self._mirror_cursor = 0
        self._deletions = None
        self._rechecks = None

    def register(self, name, target, interval, *, delay=0):
        self._jobs[name] = target, interval
        self.ctx.work.schedule(name, target, interval=interval, delay=delay)

    def wake(self, name):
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
                            ids[0], ctx.clients() or {})
        return Again(0)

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
