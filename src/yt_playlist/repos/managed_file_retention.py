"""SQL ownership checks for bounded managed-file collection; no file access."""
from contextlib import contextmanager

from yt_playlist.core.db_writes import atomic_write, reserved_write
from .base import Repo, lookup_read, snapshot_read, synchronized
from . import collection_file_writes
from . import metadata_file_writes
from . import state_document_files
from . import vibe_model_queries
from yt_playlist.core.sqlite_lifecycle import (
    compact_sparse_database,
    incremental_vacuum,
    schema_version,
    truncate_wal_checkpoint,
)
from yt_playlist.core.sql import chunked, in_placeholders

RELATIONS = {
    'descriptions': (
        ('album_description_requests', 'evidence_filename'),
        ('paid_description_access', 'evidence_filename'),
    ),
}
_PRUNABLE_PLAYBACK_EVENT_KINDS = frozenset({
    'tick', 'state', 'track_exit', 'ended', 'bye', 'volume', 'listen_start',
})
_PRUNABLE_RAW_TELEMETRY_KINDS = ('tick', 'state', 'volume', 'listen_start')
TELEMETRY_RETENTION_SECONDS = 30 * 86400
RECEIPT_RETENTION_SECONDS = 30 * 86400


def _is_required(conn, domain, path, owner=None):
    if domain in state_document_files.OWNERS:
        return state_document_files.required(conn, domain, path)
    if domain == 'metadata-runtime':
        return owner is None or metadata_file_writes.retains(conn, owner)
    if domain == 'samples':
        return conn.execute("SELECT 1 FROM sample_attributes WHERE filename=? AND file_status='ready' LIMIT 1",
                            (str(path),)).fetchone() is not None
    return any(conn.execute(f'SELECT 1 FROM {table} WHERE {column}=? LIMIT 1',
                (str(path),)).fetchone() is not None
               for table, column in RELATIONS.get(domain, ()))


class ManagedFileRetentionRepo(Repo):
    @contextmanager
    def reservation(self, domain):
        # Installed writers still require SQL admission in addition to the file
        # fence. This reservation touches no other repository or domain mutation.
        with reserved_write(self._store):
            yield

    @synchronized
    def required(self, domain, path, owner=None):
        return _is_required(self.conn, domain, path, owner)

    @snapshot_read
    def filter_unrequired(self, batch):
        metadata_owners = [entry[4] for entry in batch if entry[1] == 'metadata-runtime' and entry[4] is not None]
        retained = metadata_file_writes.retained_identities(self.conn, metadata_owners) if metadata_owners else set()
        return [
            entry for entry in batch
            if not (
                (entry[4] is None or entry[4] in retained)
                if entry[1] == 'metadata-runtime'
                else _is_required(self.conn, entry[1], entry[2], entry[4])
            )
        ]

    @synchronized
    def retained_metadata(self, identities):
        return metadata_file_writes.retained_identities(self.conn, identities)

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
        with self.conn.atomic():
            return collection_file_writes.delete_identities(
                self.conn, 'listening-evidence', identities, extra_where='selected=0',
            )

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
        with self.conn.atomic():
            return collection_file_writes.delete_identities(
                self.conn, 'recommendation-output', identities, id_column='id',
                extra_where="file_status='ready' AND display_key IS NULL",
            )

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

    def _state_owner(self):
        return getattr(self._store, '_evidence_source', self._store)

    def _prune_playback_event_documents(self, *, limit=512, max_scan=2048):
        """Retire per-tick/state playback-document receipts so orphan collection reclaims them."""
        owner = self._state_owner()
        cursor = getattr(owner, '_playback_event_doc_cursor', 0)
        deleted = 0
        scanned = 0
        while scanned < max_scan and deleted < limit:
            page_size = min(512, max_scan - scanned)
            rows = self.conn.execute(
                "SELECT id,owner_id FROM collection_file_writes "
                "WHERE kind='playback-documents' AND file_status='ready' "
                "AND owner_id>='event:' AND owner_id<'event;' AND id>? "
                "ORDER BY id LIMIT ?",
                (cursor, page_size),
            ).fetchall()
            if not rows:
                cursor = 0
                break
            cursor = rows[-1][0]
            scanned += len(rows)
            event_rows = []
            for row_id, owner_id in rows:
                suffix = owner_id[6:]
                if suffix.isdigit():
                    event_rows.append((row_id, int(suffix)))
            if event_rows:
                event_ids = sorted({event_id for _, event_id in event_rows})
                event_kinds = {}
                for batch in chunked(event_ids):
                    marks = in_placeholders(batch)
                    event_kinds.update(self.conn.execute(
                        f'SELECT id,kind FROM player_events WHERE id IN ({marks})', batch,
                    ))
                remove_ids = [
                    row_id for row_id, event_id in event_rows
                    if event_id not in event_kinds or event_kinds[event_id] in _PRUNABLE_PLAYBACK_EVENT_KINDS
                ]
                deleted += collection_file_writes.delete_identities(
                    self.conn, 'playback-documents', remove_ids[: max(0, limit - deleted)], id_column='id',
                )
            if len(rows) < page_size:
                cursor = 0
                break
        owner._playback_event_doc_cursor = cursor
        return deleted

    def _prune_raw_telemetry(self, now, *, limit=1024):
        placeholders = in_placeholders(_PRUNABLE_RAW_TELEMETRY_KINDS)
        return self.conn.execute(
            'DELETE FROM player_events WHERE id IN ('
            f'SELECT id FROM player_events WHERE kind IN ({placeholders}) AND at<? ORDER BY at, id LIMIT ?'
            ')',
            (*_PRUNABLE_RAW_TELEMETRY_KINDS, now - TELEMETRY_RETENTION_SECONDS, limit),
        ).rowcount

    def _prune_feedback_receipts(self, now, *, limit=1024):
        return self.conn.execute(
            'DELETE FROM playback_feedback_receipts WHERE capture_id IN ('
            'SELECT capture_id FROM playback_feedback_receipts WHERE observed_at<? ORDER BY observed_at, capture_id LIMIT ?'
            ')',
            (now - RECEIPT_RETENTION_SECONDS, limit),
        ).rowcount

    @snapshot_read
    def has_prunable_history(self, now):
        from yt_playlist.repos import credit_retention, individual_rankings

        conn = self.conn
        if conn.execute(
            'SELECT 1 FROM artist_credit_observations '
            'WHERE is_selected=0 AND is_capture_head=0 AND last_seen<? LIMIT 1',
            (now - credit_retention.RETIRED_PURGE_SECONDS,),
        ).fetchone() is not None:
            return True
        if conn.execute(
            'SELECT 1 FROM artist_credit_observations '
            "WHERE retired=0 AND is_selected=0 AND is_capture_head=0 "
            "AND capture_kind IN ('capture','provider_delivery') AND last_seen<? LIMIT 1",
            (now - credit_retention.RETENTION_SECONDS,),
        ).fetchone() is not None:
            return True
        placeholders = in_placeholders(_PRUNABLE_RAW_TELEMETRY_KINDS)
        if conn.execute(
            f'SELECT 1 FROM player_events WHERE kind IN ({placeholders}) AND at<? LIMIT 1',
            (*_PRUNABLE_RAW_TELEMETRY_KINDS, now - TELEMETRY_RETENTION_SECONDS),
        ).fetchone() is not None:
            return True
        if conn.execute(
            'SELECT 1 FROM playback_feedback_receipts WHERE observed_at<? LIMIT 1',
            (now - RECEIPT_RETENTION_SECONDS,),
        ).fetchone() is not None:
            return True
        if conn.execute(
            'SELECT 1 FROM measurements m '
            'WHERE m.used_by_model=0 '
            'AND NOT EXISTS (SELECT 1 FROM recording_vibes rv '
            'WHERE rv.recording_id=m.recording_id AND rv.vibe=m.vibe AND rv.measurement_id=m.id) '
            "AND (m.source='provider_measurement' "
            'OR (m.measured_at IS NOT NULL AND m.measured_at<?) '
            'OR EXISTS (SELECT 1 FROM recording_vibes rv2 WHERE rv2.recording_id=m.recording_id AND rv2.vibe=m.vibe)) '
            'LIMIT 1',
            (now - 7 * 86400,),
        ).fetchone() is not None:
            return True
        if conn.execute(
            "SELECT 1 FROM recommendation_pools WHERE surface='radio' AND pool_key='ppr' "
            'AND NOT EXISTS (SELECT 1 FROM taste_groups WHERE external_key=mode_key AND name IS NOT NULL) LIMIT 1'
        ).fetchone() is not None:
            return True
        if conn.execute(
            "SELECT 1 FROM recommendation_pools WHERE surface LIKE 'vibe:%' AND eligible_count>? LIMIT 1",
            (individual_rankings.VIBE_POOL_CAP,),
        ).fetchone() is not None:
            return True
        if conn.execute(
            "SELECT 1 FROM recommendation_pools WHERE surface='radio' AND pool_key='ppr' AND eligible_count>? LIMIT 1",
            (individual_rankings.PPR_POOL_CAP,),
        ).fetchone() is not None:
            return True
        owner = self._state_owner()
        db_epoch_fn = getattr(owner, 'db_epoch', None)
        cur_epoch = db_epoch_fn(conn) if callable(db_epoch_fn) else None
        metadata_after = int(getattr(owner, '_metadata_select_prune_after', 0))
        if (metadata_after > 0
                or cur_epoch is None
                or cur_epoch != getattr(owner, '_clean_metadata_select_epoch', None)):
            if conn.execute(
                "SELECT 1 FROM recording_metadata_events WHERE operation='select' AND id>? LIMIT 1",
                (metadata_after,),
            ).fetchone() is not None:
                return True
        playback_cursor = int(getattr(owner, '_playback_event_doc_cursor', 0))
        if (playback_cursor > 0
                or cur_epoch is None
                or cur_epoch != getattr(owner, '_clean_playback_doc_epoch', None)):
            if conn.execute(
                "SELECT 1 FROM collection_file_writes WHERE kind='playback-documents' AND id>? LIMIT 1",
                (playback_cursor,),
            ).fetchone() is not None:
                return True
        return False

    @synchronized
    def maintain_history(self, now):
        from yt_playlist.repos import credit_retention, individual_rankings, metadata_history
        owner = self._state_owner()
        with atomic_write(self._store):
            after = getattr(owner, '_metadata_select_prune_after', 0)
            pruned_metadata, next_after = metadata_history.prune_routine_selections(
                self.conn, after_id=after, limit=2048,
            )
            owner._metadata_select_prune_after = next_after
            measurements_pruned, samples_pruned = vibe_model_queries.prune_unused_measurements(
                self.conn, now, limit=512,
            )
            pools_removed, pool_candidates_trimmed = individual_rankings.prune_pools(self.conn)
            result = {
                'credits': credit_retention.step(self.conn, now),
                'raw_telemetry': self._prune_raw_telemetry(now),
                'playback_events': self._prune_playback_event_documents(),
                'feedback_receipts': self._prune_feedback_receipts(now),
                'measurements': measurements_pruned,
                'measurement_samples': samples_pruned,
                'metadata_selects': pruned_metadata,
                'pools_removed': pools_removed,
                'pool_candidates_trimmed': pool_candidates_trimmed,
            }
        db_epoch_fn = getattr(owner, 'db_epoch', None)
        if callable(db_epoch_fn):
            epoch = db_epoch_fn(self.conn)
            if epoch is not None:
                if pruned_metadata == 0 and next_after == 0:
                    owner._clean_metadata_select_epoch = epoch
                else:
                    owner._clean_metadata_select_epoch = None
                if result['playback_events'] == 0 and getattr(owner, '_playback_event_doc_cursor', 0) == 0:
                    owner._clean_playback_doc_epoch = epoch
                else:
                    owner._clean_playback_doc_epoch = None
        return result

    @synchronized
    def next_pack_file_id(self):
        with atomic_write(self._store):
            row = self.conn.execute(
                "UPDATE sqlite_sequence SET seq=seq+1 WHERE name='collection_file_writes' RETURNING seq"
            ).fetchone()
            if row is not None:
                return int(row[0])
            existing = self.conn.execute(
                'SELECT max(COALESCE((SELECT MAX(id) FROM collection_file_writes),0),'
                'COALESCE((SELECT MAX(pack_file_id) FROM collection_file_writes),0))'
            ).fetchone()[0] or 0
            next_id = int(existing) + 1
            self.conn.execute(
                "INSERT INTO sqlite_sequence(name, seq) VALUES ('collection_file_writes', ?)",
                (next_id,),
            )
            return next_id

    @snapshot_read
    def pack_candidates(self, kind, *, limit=128, max_bytes=256 * 1024):
        extra = ' AND selected=1' if kind == 'runtime-metadata' else ''
        return [tuple(row) for row in self.conn.execute(
            'SELECT id,file_address,content_digest,byte_size '
            'FROM collection_file_writes '
            "WHERE id>0 AND kind=? AND file_status='ready' "
            f'AND pack_file_id IS NULL AND byte_size<=?{extra} '
            'ORDER BY id LIMIT ?',
            (kind, max_bytes, limit),
        )]

    @synchronized
    def commit_packed_files(self, kind, pack_file_id, placements):
        if not placements:
            return 0
        extra = ' AND selected=1' if kind == 'runtime-metadata' else ''
        updated = 0
        with atomic_write(self._store):
            for row_id, digest, offset, length in placements:
                updated += self.conn.execute(
                    'UPDATE collection_file_writes '
                    'SET pack_file_id=?, pack_offset=?, pack_length=? '
                    "WHERE id=? AND kind=? AND file_status='ready' "
                    f'AND pack_file_id IS NULL AND content_digest=?{extra}',
                    (pack_file_id, offset, length, row_id, kind, digest),
                ).rowcount
        return updated

    @synchronized
    def reclaim_pages(self, pages=256):
        vacuum = incremental_vacuum(self.conn, pages=pages)
        wal = truncate_wal_checkpoint(self.conn)
        compacted = {'vacuumed': False, 'before_bytes': 0, 'after_bytes': 0}
        if not self._store.activity_paused:
            import time as _time
            now_mono = _time.monotonic()
            if now_mono >= getattr(self, '_next_sparse_vacuum_at', 0.0):
                compacted = compact_sparse_database(self.conn)
                if compacted.get('vacuumed'):
                    revisions = getattr(self._store, '_snapshot_revisions', None)
                    if revisions is not None:
                        # VACUUM increments SQLite's internal schema_version without altering schema.
                        revisions.schema_version = schema_version(self.conn)
                self._next_sparse_vacuum_at = now_mono + 300.0
        return {**vacuum, 'wal': wal, 'compacted': compacted,
                'pending': bool(vacuum['pending'] or wal['pending'])}
