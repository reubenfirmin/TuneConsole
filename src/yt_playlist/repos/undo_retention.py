"""Bounded SQL retention for 7-day undo history and recovery references."""
import json

from yt_playlist.core.action_policy import SETTLED_STATUSES, UNDO_RETENTION_SECONDS
from yt_playlist.core.playlist_backup_paths import record_id as backup_record_id
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.repos import action_backup_inventory, recording_relationships
from yt_playlist.repos.base import Repo, snapshot_read, synchronized
from yt_playlist.core.sql import chunked, in_placeholders


def prune_expired_edit_undo(conn, now, *, retention_seconds=UNDO_RETENTION_SECONDS, limit=256):
    """Clear playlist edit_undo snapshots older than the 7-day undo window."""
    cutoff = now - retention_seconds
    rows = conn.execute('''
        SELECT id FROM playlists
        WHERE edit_undo IS NOT NULL AND (last_changed IS NULL OR last_changed < ?)
        ORDER BY id
        LIMIT ?
    ''', (cutoff, limit + 1)).fetchall()
    has_more = len(rows) > limit
    ids = [row[0] for row in rows[:limit]]
    if not ids:
        return 0, False
    cleared = 0
    for batch in chunked(ids):
        marks = in_placeholders(batch)
        cleared += conn.execute(
            f'UPDATE playlists SET edit_undo=NULL WHERE id IN ({marks}) '
            'AND edit_undo IS NOT NULL AND (last_changed IS NULL OR last_changed < ?)',
            (*batch, cutoff),
        ).rowcount
    return cleared, has_more


def prune_expired_actions(conn, now, *, retention_seconds=UNDO_RETENTION_SECONDS, limit=64):
    """Delete settled actions older than 7 days, preserving active and referenced rows.

    Orders descending so undo records expire before the original actions they
    reference via undo_of_action_id. Deleting action_steps,
    action_targets and actions automatically bumps ownership_revision so
    CollectionRetention reclaims their state.db.collections documents.
    """
    cutoff = now - retention_seconds
    settled = in_placeholders(SETTLED_STATUSES)
    deleted = []
    has_more = False
    while len(deleted) < limit:
        remaining = limit - len(deleted)
        rows = conn.execute(f'''
            SELECT a.id FROM actions a
            WHERE a.status IN ({settled})
              AND COALESCE(a.executed_at, a.created_at) IS NOT NULL
              AND COALESCE(a.executed_at, a.created_at) < ?
              AND NOT EXISTS (
                  SELECT 1 FROM action_steps s
                  WHERE s.action_id = a.id
                    AND (s.outcome = 'unknown' OR s.phase NOT IN ('complete', 'cancelled'))
              )
              AND NOT EXISTS (
                  SELECT 1 FROM action_targets t
                  WHERE t.action_id = a.id AND t.claim_token IS NOT NULL
              )
              AND NOT EXISTS (
                  SELECT 1 FROM actions child
                  WHERE child.undo_of_action_id = a.id
              )
            ORDER BY a.id DESC
            LIMIT ?
        ''', (*SETTLED_STATUSES, cutoff, remaining + 1)).fetchall()
        if not rows:
            break
        if len(rows) > remaining:
            has_more = True
        batch_ids = [row[0] for row in rows[:remaining]]
        marks = in_placeholders(batch_ids)
        conn.execute(f'DELETE FROM action_steps WHERE action_id IN ({marks})', batch_ids)
        conn.execute(f'DELETE FROM action_targets WHERE action_id IN ({marks})', batch_ids)
        conn.execute(f'DELETE FROM actions WHERE id IN ({marks})', batch_ids)
        deleted.extend(batch_ids)
        if not has_more:
            # One extra pass catches parents whose only child was just deleted.
            continue
        break
    return deleted, has_more


def referenced_playlist_backup_ids(conn):
    """Return every playlist-backup capture UUID still owned by any remaining action."""
    referenced = set()
    for (filename,) in conn.execute(
            'SELECT backup_filename FROM action_steps WHERE backup_filename IS NOT NULL'):
        capture_id = backup_record_id(filename)
        if capture_id is not None:
            referenced.add(capture_id)
    for (raw,) in conn.execute(
            f"SELECT {action_backup_inventory.COLUMN} FROM actions WHERE {action_backup_inventory.COLUMN} <> '[]'"):
        try:
            items = json.loads(raw)
        except (ValueError, TypeError):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            for field in ('filename', 'retained_filename'):
                capture_id = backup_record_id(item.get(field))
                if capture_id is not None:
                    referenced.add(capture_id)
    return referenced


def expired_playlist_backups(conn, now, *, retention_seconds=UNDO_RETENTION_SECONDS, limit=128):
    """List expired playlist-backup receipts no longer referenced by any action."""
    cutoff = now - retention_seconds
    referenced = referenced_playlist_backup_ids(conn)
    candidates = []
    has_more = False
    after = 0
    while len(candidates) < limit:
        rows = conn.execute('''
            SELECT id, owner_id FROM collection_file_writes
            WHERE kind='playlist-backup' AND playlist_captured_at < ? AND id > ?
            ORDER BY id
            LIMIT ?
        ''', (cutoff, after, limit + 1)).fetchall()
        if not rows:
            break
        for row in rows:
            after = row['id']
            if row['owner_id'] in referenced:
                continue
            if len(candidates) >= limit:
                has_more = True
                break
            candidates.append((row['id'], row['owner_id']))
        if has_more or len(rows) <= limit:
            break
    return candidates, has_more


def delete_playlist_backup_receipts(conn, candidates):
    """Delete playlist-backup receipts after verifying they remain unreferenced."""
    if not candidates:
        return 0
    referenced = referenced_playlist_backup_ids(conn)
    safe_ids = [row_id for row_id, owner_id in candidates if owner_id not in referenced]
    if not safe_ids:
        return 0
    removed = 0
    for batch in chunked(safe_ids):
        marks = in_placeholders(batch)
        removed += conn.execute(
            f"DELETE FROM collection_file_writes WHERE kind='playlist-backup' AND id IN ({marks})",
            batch,
        ).rowcount
    return removed


def active_action_ids(conn):
    """Return all currently retained action IDs for undo-lock ownership checks."""
    return {row[0] for row in conn.execute('SELECT id FROM actions')}


class UndoRetentionRepo(Repo):
    @finalizer
    @synchronized
    def prune_relationships(self, now, *, retention_seconds=UNDO_RETENTION_SECONDS, limit=512):
        with self.conn.atomic():
            return recording_relationships.prune_expired_revisions(
                self.conn, now, retention_seconds=retention_seconds, limit=limit)

    @finalizer
    @synchronized
    def prune_edit_undo(self, now, *, retention_seconds=UNDO_RETENTION_SECONDS, limit=256):
        with self.conn.atomic():
            return prune_expired_edit_undo(
                self.conn, now, retention_seconds=retention_seconds, limit=limit)

    @finalizer
    @synchronized
    def prune_actions(self, now, *, retention_seconds=UNDO_RETENTION_SECONDS, limit=64):
        with self.conn.atomic():
            return prune_expired_actions(
                self.conn, now, retention_seconds=retention_seconds, limit=limit)

    @snapshot_read
    def expired_playlist_backups(self, now, *, retention_seconds=UNDO_RETENTION_SECONDS, limit=128):
        return expired_playlist_backups(
            self.conn, now, retention_seconds=retention_seconds, limit=limit)

    @finalizer
    @synchronized
    def delete_playlist_backup_receipts(self, candidates):
        with self.conn.atomic():
            return delete_playlist_backup_receipts(self.conn, candidates)

    @snapshot_read
    def active_action_ids(self):
        return active_action_ids(self.conn)
