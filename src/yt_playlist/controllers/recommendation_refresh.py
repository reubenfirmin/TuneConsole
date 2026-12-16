"""Recommendation refresh admission over a durable notification and fit version."""
from yt_playlist.core.worker_coordinator import finalizer

VERSION = '3'


class RecommendationRefresh:
    def __init__(self, repository):
        self.repository = repository

    def has_pending_changes(self):
        return self.repository.revision() is not None or self.version() != VERSION

    def version(self):
        return self.repository.version()

    @finalizer
    def complete_fit(self, revision):
        self.repository.complete_fit(VERSION, revision)

    def revision(self):
        return self.repository.revision()

    def pending_count(self):
        return self.repository.pending_count()

    @finalizer
    def enqueue(self):
        return self.repository.enqueue()

    @finalizer
    def publish_notification(self):
        return self.repository.publish_notification()

    @finalizer
    def acknowledge(self, revision):
        return self.repository.acknowledge(revision)
