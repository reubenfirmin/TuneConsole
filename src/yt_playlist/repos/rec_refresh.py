"""Record changed inputs for the next scheduled recommendation grooming pass.

This is evidence state, not a scheduling signal. Never add a worker wakeup,
request-time refresh or callback here; RecWorker reads it on its fixed cadence.
"""
from yt_playlist.repos.content_preparation_state import FIT_VERSION
from yt_playlist.repos.recommendation_invalidation import queue_refresh
from yt_playlist.repos.worker_settings import read, save
from yt_playlist.repos.base import Repo, synchronized


def _counters(conn):
    return conn.execute(
        'SELECT refresh_revision, refresh_acknowledged FROM rec_vibe_pending WHERE position=0'
    ).fetchone()


class RecRefreshRepo(Repo):
    @synchronized
    def version(self):
        return read(self.conn, FIT_VERSION)

    @synchronized
    def save_version(self, version):
        with self.conn.atomic(join=True):
            save(self.conn, FIT_VERSION, version)

    @synchronized
    def complete_fit(self, version, revision):
        with self.conn.atomic(join=True):
            save(self.conn, FIT_VERSION, version)
            self._acknowledge(revision)

    @synchronized
    def revision(self):
        revision, acknowledged = _counters(self.conn)
        return revision if revision != acknowledged else None

    @synchronized
    def pending_count(self):
        revision, acknowledged = _counters(self.conn)
        return max(0, revision - acknowledged)

    @synchronized
    def enqueue(self):
        with self.conn.atomic(join=True):
            queue_refresh(self.conn)

    @synchronized
    def publish_notification(self):
        """Commit this notification, or join the publisher's transaction."""
        with self.conn.atomic(join=True):
            queue_refresh(self.conn)

    @synchronized
    def acknowledge(self, revision):
        """Commit acknowledgement of only the notification captured before this fit."""
        with self.conn.atomic():
            self._acknowledge(revision)

    def _acknowledge(self, revision):
        if revision is None:
            return
        # Retire the captured batch even if more requests arrived during the
        # fit. Counting that batch again would immediately admit another fit.
        current, acknowledged = _counters(self.conn)
        if acknowledged < revision <= current:
            self.conn.execute(
                'UPDATE rec_vibe_pending SET refresh_acknowledged=? WHERE position=0',
                (revision,),
            )
