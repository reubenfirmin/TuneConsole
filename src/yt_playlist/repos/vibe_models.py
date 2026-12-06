"""Serialized runtime access to shared vibe model SQL records."""
from yt_playlist.core.db_revisions import keyed_reads
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.repos import vibe_model_file_writes, vibe_model_queries
from yt_playlist.repos.base import Repo, synchronized


class VibeModelsRepo(Repo):
    @finalizer
    @synchronized
    def reserve_file(self, generation, size):
        with self.conn.atomic():
            return vibe_model_file_writes.reserve(self.conn, generation, size)

    @finalizer
    @synchronized
    def complete_file(self, identity, generation, size):
        with self.conn.atomic():
            vibe_model_file_writes.complete(self.conn, identity, generation, size)

    @finalizer
    @synchronized
    def delete_files(self, identities):
        if not identities:
            return 0
        with self.conn.atomic():
            return vibe_model_file_writes.delete_identities(self.conn, identities)

    @synchronized
    def file_reference(self, generation):
        with keyed_reads(self._store, 'collection_file_writes', (bytes.fromhex(generation).hex(),)):
            return vibe_model_file_writes.selected(self.conn, generation)

    @synchronized
    def file_references(self):
        return vibe_model_file_writes.selected_files(self.conn)

    @synchronized
    def assert_idle(self):
        return vibe_model_queries.assert_idle(self.conn)

    @synchronized
    def measurements(self, identities):
        return vibe_model_queries.measurement_rows(self.conn, identities)

    @synchronized
    def receipt_facts(self, prediction, artists):
        return vibe_model_queries.receipt_facts(self.conn, prediction, artists)

    @finalizer
    @synchronized
    def install_receipts(self, generations, roots, markers):
        return vibe_model_queries.install_receipts(self.conn, generations, roots, markers)

    @synchronized
    def referenced(self, generation):
        return vibe_model_queries.referenced_file(
            self.conn, generation, self.file_reference, self._file_digest)

    def _file_digest(self, identity):
        return vibe_model_file_writes.digest(self.conn, identity)
