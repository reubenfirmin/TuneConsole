"""SQL metadata and atomic heads for the Home mix cache."""
from yt_playlist.repos import home_outputs
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.repos import publication_files
from yt_playlist.repos.base import Repo, lookup_read, synchronized
from . import home_display_records, recommendation_file_writes


class HomeCacheRepo(Repo):
    @finalizer
    @synchronized
    def input_revision(self, dependencies):
        revisions = self._store._snapshot_revisions
        external = self.conn.execute('PRAGMA data_version').fetchone()[0]
        return revisions, external, revisions.capture(dependencies)

    @finalizer
    @synchronized
    def reserve_file(self, surface, chunk_key, integrity):
        with self.conn.atomic():
            return recommendation_file_writes.reserve(self.conn, 'home_display_files', surface, chunk_key, integrity)

    @finalizer
    @synchronized
    def discard_pending_files(self, identities):
        with self.conn.atomic():
            return recommendation_file_writes.discard_pending(self.conn, identities)

    @lookup_read
    def unchanged(self, prepared):
        """Identical bytes retain their existing head, files and evidence roots."""
        row = publication_files.fields(self.conn, home_outputs.PREFIX + prepared.surface, 'content_digest')
        return bool(row and row[0] == prepared.digest)

    @lookup_read
    def published_after(self, surface, started_at):
        row = publication_files.fields(self.conn, home_outputs.PREFIX + surface, 'built_at')
        return bool(row and row[0] is not None and row[0] > started_at)

    @synchronized
    def document(self, surface):
        return home_outputs.manifest(self.conn, surface)

    @synchronized
    def publication_id(self, surface):
        row = publication_files.fields(self.conn, home_outputs.PREFIX + surface, 'id')
        return row[0] if row else None

    @finalizer
    @synchronized
    def publish(self, prepared, filenames, roots, *, input_revision=None, file_ids=()):
        with self.conn.atomic(join=True):
            if self.unchanged(prepared) and not file_ids:
                return
            if not file_ids or len(file_ids) != len(filenames):
                raise ValueError('Home files require their pending SQL identities')
            for identity, (surface, key, *reference) in zip(file_ids, filenames):
                recommendation_file_writes.complete(self.conn, identity, 'home_display_files', surface, key, reference)
            return home_display_records.publish_files(self.conn, prepared, filenames, roots=roots,
                                              input_revision=input_revision)

    @lookup_read
    def present(self, surface):
        return home_outputs.present(self.conn, surface)
