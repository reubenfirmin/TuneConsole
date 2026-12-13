"""Coordinate bounded storage maintenance and file-protection lifetimes."""
from yt_playlist.core.worker_coordinator import finalizer


class Retention:
    def __init__(self, database, enrichment, models, embeddings, profiles, predictions, managed, collections,
                 undo=None):
        self.database = database
        self.enrichment, self.models = enrichment, models
        self.embeddings = embeddings
        self.profiles = profiles
        self.predictions = predictions
        self.managed = managed
        self.collections = collections
        self.undo = undo
        self._lock = database._lock

    @property
    def conn(self):
        return self.database.conn

    # Each established owner controls its own writer admission, file fences and
    # iterator lifetime. Do not hold the serving lock across a complete turn.
    def maintain_managed_files(self, now):
        removed = self.enrichment.expire_provider_alternatives(now)
        return (removed or 0) + self.managed.maintain(now)

    def managed_pending(self):
        return bool(getattr(self.enrichment, 'pending_expiry', False) or getattr(self.managed, 'pending', False))

    def maintain_prediction_provenance(self, now):
        return self.predictions.maintain(now)

    def provenance_pending(self):
        return bool(getattr(self.predictions, 'pending_collection', False))

    def collect_musical_profiles(self, now):
        return self.profiles.collect(now)

    def profiles_pending(self):
        return bool(getattr(self.profiles, 'pending_collection', False))

    def collect_embeddings(self, now):
        return self.embeddings.collect(now)

    def embeddings_pending(self):
        return bool(getattr(self.embeddings, 'pending_collection', False))

    @finalizer
    def maintain_runtime_history(self, now):
        return self.managed.repository.maintain_history(now)

    def maintain_undo_history(self, now):
        if self.undo is None:
            return {'relationships': 0, 'edit_undo': 0, 'actions': 0,
                    'playlist_backups': 0, 'undo_locks': 0, 'pending': False}
        return self.undo.maintain(now)

    @finalizer
    def reclaim_database_pages(self, pages=256):
        return self.managed.repository.reclaim_pages(pages=pages)

    def maintain_collection_recovery(self):
        return self.collections.maintain()

    def collection_recovery_pending(self):
        return self.collections.pending()

    def close(self):
        """Release disposable directory iterators after the worker has stopped."""
        self.managed.close()
        self.collections.close()
