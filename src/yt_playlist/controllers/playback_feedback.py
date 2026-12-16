"""Capture observations and record receipts after their projection succeeds."""
from contextlib import contextmanager

from yt_playlist.core.worker_coordinator import finalizer


class PlaybackFeedback:
    def __init__(self, repository, queue, store):
        self.repository, self.queue, self.store = repository, queue, store

    def capture(self, kind, identity, body, now):
        return self.queue.capture(kind, identity, body, now)

    def pending(self):
        return self.queue.pending()

    def has_pending_observations(self):
        return self.queue.file.has_observations()

    def queued_rating(self, identity, video):
        return self.queue.rating(identity, video)

    def sync_rating_protections(self, identity, **options):
        return self.queue.sync_rating_protections(identity, **options)

    def observations(self, names=None):
        # Ratings own their independent attribution/delivery worker. An older
        # unrelated observation cannot hold them, nor can provider failure hold
        # playback processing.
        return (row for row in self.queue.file.rows(names=names)
                if row['kind'] != 'recording_rating')

    def next_observation(self):
        return next(self.observations(), None)

    def acknowledge_observation(self, row):
        self.queue.discard(row)

    @contextmanager
    def replaying(self, *, frontend=False):
        lock = self.queue.frontend_replaying if frontend else self.queue.replaying
        admitted = not self.store.activity_paused and lock.acquire(blocking=False)
        try:
            yield admitted
        finally:
            if admitted:
                lock.release()

    def apply_observation(self, row, prepare, project):
        if self.store.activity_paused:
            return None
        result = self.repository.receipt_result(row['capture_id'])
        if result is not None:
            return result
        # Catalog acquisition may compare local and YouTube descriptions. Its
        # own short publishers run before the receipt transaction, on readers.
        return self._publish_observation(prepare(self.store, row), project)

    @finalizer
    def _publish_observation(self, row, project):
        with self.repository.try_access() as available:
            if not available or self.store.activity_paused:
                return None
            result = self.repository.receipt_result(row['capture_id'])
            if result is not None:
                return result
            with self.repository.projection():
                result = self.repository.receipt_result(row['capture_id'])
                if result is None:
                    result = bool(project(self.store, row))
                    self.repository.record_receipt(row, result)
        return result
