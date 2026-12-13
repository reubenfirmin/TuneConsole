"""SQL ownership checks for bounded managed-file collection; no file access."""
from contextlib import contextmanager

from yt_playlist.core.db_writes import atomic_write, reserved_write
from .base import Repo, lookup_read, snapshot_read, synchronized
from . import metadata_file_writes
from . import state_document_files
from . import vibe_model_queries
from yt_playlist.core.sqlite_lifecycle import incremental_vacuum, truncate_wal_checkpoint
from yt_playlist.core.sql import chunked, in_placeholders

RELATIONS = {
    'descriptions': (
        ('album_description_requests', 'evidence_filename'),
        ('paid_description_access', 'evidence_filename'),
    ),
}


class ManagedFileRetentionRepo(Repo):
    @contextmanager
    def reservation(self, domain):
        # Installed writers still require SQL admission in addition to the file
        # fence. This reservation touches no other repository or domain mutation.
        with reserved_write(self._store):
            yield

    @synchronized
    def required(self, domain, path, owner=None):
        if domain in state_document_files.OWNERS:
            return state_document_files.required(self.conn, domain, path)
        if domain == 'metadata-runtime':
            return owner is None or metadata_file_writes.retains(self.conn, owner)
        if domain == 'samples':
            return self.conn.execute("SELECT 1 FROM sample_attributes WHERE filename=? AND file_status='ready' LIMIT 1",
                                     (str(path),)).fetchone() is not None
        return any(self.conn.execute(f'SELECT 1 FROM {table} WHERE {column}=? LIMIT 1',
                    (str(path),)).fetchone() is not None
                   for table, column in RELATIONS.get(domain, ()))

    @synchronized
    def delete_metadata_receipts(self, identities):
        if not identities:
            return 0
        with self.conn.atomic():
            return metadata_file_writes.delete_unselected(self.conn, identities)

    @snapshot_read
    def unselected_evidence_receipts(self, *, limit=256):
        return [(row[0], row[1]) for row in self.conn.execute(
            "SELECT file_address,receipt_subkind FROM collection_file_writes "
            "WHERE kind='listening-evidence' AND selected=0 AND file_status='ready' ORDER BY file_address LIMIT ?",
            (limit,))]

    @synchronized
    def delete_evidence_receipts(self, identities):
        ids = [int(identity) for identity in dict.fromkeys(identities) if type(identity) is int and identity > 0]
        if not ids:
            return 0
        removed = 0
        with self.conn.atomic():
            for batch in chunked(ids):
                marks = in_placeholders(batch)
                removed += self.conn.execute(
                    f"DELETE FROM collection_file_writes WHERE kind='listening-evidence' "
                    f'AND file_address IN ({marks}) AND selected=0', batch).rowcount
        return removed

    @snapshot_read
    def detached_recommendation_receipts(self, after_address=0, *, limit=256):
        return [(row[0], row[1]) for row in self.conn.execute(
            'SELECT id,file_address FROM collection_file_writes '
            "WHERE kind='recommendation-output' AND file_status='ready' "
            'AND display_key IS NULL AND file_address>? '
            'ORDER BY file_address LIMIT ?', (int(after_address), limit))]

    @snapshot_read
    def protected_recommendation_files(self, names):
        from yt_playlist.repos import recommendation_outputs
        from yt_playlist.repos import publication_files

        owned = set()
        if not names:
            return owned
        marks = in_placeholders(names)
        for owner in recommendation_outputs.OUTPUT_OWNERS:
            if owner in recommendation_outputs.SAVED_OUTPUTS:
                owned.update(recommendation_outputs.protected_saved(self.conn, owner, names))
                continue
            if owner in recommendation_outputs.PUBLICATION_TABLES:
                prefix = publication_files.PREFIXES[recommendation_outputs.PUBLICATION_TABLES[owner]]
                owned.update(publication_files.protected_parts(self.conn, prefix, names))
                continue
            table = owner
            owned.update(row[0] for row in self.conn.execute(
                f'SELECT DISTINCT filename FROM {table} WHERE filename IN ({marks})', names))
        return owned

    @synchronized
    def delete_detached_recommendation_receipts(self, identities):
        ids = [int(identity) for identity in dict.fromkeys(identities) if type(identity) is int and identity > 0]
        if not ids:
            return 0
        removed = 0
        with self.conn.atomic():
            for batch in chunked(ids):
                marks = in_placeholders(batch)
                removed += self.conn.execute(
                    f'DELETE FROM collection_file_writes WHERE id IN ({marks}) '
                    "AND kind='recommendation-output' AND file_status='ready' "
                    'AND display_key IS NULL', batch).rowcount
        return removed

    @lookup_read
    def max_pending_receipt_id(self):
        row = self.conn.execute(
            "SELECT MAX(id) FROM collection_file_writes WHERE file_status='pending' AND id>0").fetchone()
        return row[0] if row else None

    @snapshot_read
    def pending_receipts_up_to(self, max_id, *, limit=256):
        return [tuple(row) for row in self.conn.execute(
            'SELECT id,kind,owner_id,file_address FROM collection_file_writes '
            "WHERE file_status='pending' AND id>0 AND id<=? "
            'ORDER BY id LIMIT ?', (max_id, limit))]

    @synchronized
    def delete_pending_receipts(self, identities):
        ids = [int(identity) for identity in dict.fromkeys(identities) if type(identity) is int and identity > 0]
        if not ids:
            return 0
        removed = 0
        accuracy = False
        with self.conn.atomic():
            for batch in chunked(ids):
                marks = in_placeholders(batch)
                deleted = self.conn.execute(
                    f"DELETE FROM collection_file_writes WHERE id IN ({marks}) "
                    "AND id>0 AND file_status='pending' AND selected=0 "
                    "AND display_key IS NULL "
                    'AND NOT EXISTS(SELECT 1 FROM recordings WHERE musical_profile_file_id=collection_file_writes.file_address) '
                    'AND NOT EXISTS(SELECT 1 FROM rec_musical_sources WHERE musical_profile_file_id=collection_file_writes.file_address) '
                    'AND NOT EXISTS(SELECT 1 FROM predictions WHERE provenance_file_id=collection_file_writes.file_address) '
                    'RETURNING kind', batch).fetchall()
                removed += len(deleted)
                accuracy |= any(kind == 'vibe-model' for kind, in deleted)
            if accuracy:
                vibe_model_queries.accuracy_changed(self.conn)
        return removed

    @synchronized
    def maintain_history(self, now):
        from yt_playlist.repos import credit_retention
        with atomic_write(self._store):
            return {'credits': credit_retention.step(self.conn, now)}

    @synchronized
    def reclaim_pages(self, pages=256):
        vacuum = incremental_vacuum(self.conn, pages=pages)
        wal = truncate_wal_checkpoint(self.conn)
        return {**vacuum, 'wal': wal, 'pending': bool(vacuum['pending'] or wal['pending'])}
