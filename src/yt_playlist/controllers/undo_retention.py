"""Coordinate 7-day undo history trimming across SQLite, playlist backups, and undo locks."""
import hashlib
import os
from pathlib import Path

from yt_playlist.core.action_policy import UNDO_RETENTION_SECONDS
from yt_playlist.core.worker_coordinator import finalize


def _try_unlink_lock(path):
    """Unlink a lock file only after acquiring a non-blocking OS lock on the same inode."""
    path = Path(path)
    if os.name == 'nt':
        import msvcrt
        try:
            with path.open('r+b') as stream:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    return False
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            path.unlink(missing_ok=True)
            return True
        except OSError:
            return False
    import fcntl
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        except OSError:
            return False
        try:
            fd_stat = os.fstat(fd)
            path_stat = os.stat(path)
        except FileNotFoundError:
            return False
        if (fd_stat.st_dev, fd_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino):
            return False
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        except OSError:
            return False
        return True
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class UndoRetention:
    def __init__(self, repository, *, backups_dir, locks_dir, database_identity,
                 retention_seconds=UNDO_RETENTION_SECONDS):
        self.repository = repository
        self.backups_dir = backups_dir
        self.locks_dir = locks_dir
        self.database_identity = database_identity
        self.retention_seconds = retention_seconds

    def _lock_key(self, action_id):
        return hashlib.sha256(f'{self.database_identity}:{action_id}'.encode()).hexdigest()

    def maintain(self, now):
        """Run one bounded pass over all 7-day undo retention owners."""
        pending = False

        rel_count, rel_more = finalize(
            self.repository.prune_relationships, now, retention_seconds=self.retention_seconds)
        pending = pending or rel_more

        edit_count, edit_more = finalize(
            self.repository.prune_edit_undo, now, retention_seconds=self.retention_seconds)
        pending = pending or edit_more

        pruned_actions, actions_more = finalize(
            self.repository.prune_actions, now, retention_seconds=self.retention_seconds)
        pending = pending or actions_more

        locks_removed = 0
        locks_root = Path(self.locks_dir())
        if pruned_actions and locks_root.is_dir():
            for action_id in pruned_actions:
                if _try_unlink_lock(locks_root / f'{self._lock_key(action_id)}.lock'):
                    locks_removed += 1

        # Read expired unreferenced playlist backups on the current reader,
        # unlink files outside SQLite, then remove their SQL receipts in finalize.
        backup_candidates, backups_more = self.repository.expired_playlist_backups(
            now, retention_seconds=self.retention_seconds)
        pending = pending or backups_more
        backups_removed = 0
        if backup_candidates:
            backups_root = Path(self.backups_dir())
            unlinked = []
            for row_id, owner_id in backup_candidates:
                path = backups_root / f'{owner_id}.json'
                try:
                    path.unlink(missing_ok=True)
                    unlinked.append((row_id, owner_id))
                except OSError:
                    continue
            if unlinked:
                backups_removed = finalize(self.repository.delete_playlist_backup_receipts, unlinked)

        # Sweep stale unowned .lock files older than 7 days in undo-locks/.
        if locks_root.is_dir():
            cutoff = now - self.retention_seconds
            active_keys = {self._lock_key(aid) for aid in self.repository.active_action_ids()}
            scanned = 0
            try:
                with os.scandir(locks_root) as entries:
                    for entry in entries:
                        if not entry.name.endswith('.lock'):
                            continue
                        stem = entry.name[:-5]
                        if stem in active_keys:
                            continue
                        scanned += 1
                        if scanned > 128:
                            pending = True
                            break
                        try:
                            stat = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if stat.st_mtime < cutoff and _try_unlink_lock(entry.path):
                            locks_removed += 1
            except OSError:
                pass

        return {
            'relationships': rel_count,
            'edit_undo': edit_count,
            'actions': len(pruned_actions),
            'playlist_backups': backups_removed,
            'undo_locks': locks_removed,
            'pending': pending,
        }
