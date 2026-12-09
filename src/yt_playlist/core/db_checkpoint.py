"""Keep maintenance WAL checkpoints outside the serving connection lock.

The commit keeps SQLite's configured durability. Only the automatic copy of committed WAL
pages back into the database is deferred; a private connection checkpoints them passively.
"""
from contextlib import closing, contextmanager
import logging
import sqlite3

from yt_playlist.core.db_diagnostics import DiagnosticConnection
from yt_playlist.core.sqlite_lifecycle import (
    JOURNAL_SIZE_LIMIT_BYTES,
    WAL_TRUNCATE_THRESHOLD_BYTES,
    passive_wal_checkpoint,
    set_wal_autocheckpoint,
    wal_autocheckpoint,
    wal_file_size,
)

log = logging.getLogger(__name__)


@contextmanager
def deferred_autocheckpoint(conn, enabled):
    """Yield whether to checkpoint later; restore policy before releasing the serving lock."""
    if not enabled:
        yield False
        return
    threshold = wal_autocheckpoint(conn)
    if not threshold:
        # An explicitly disabled automatic policy also opts out of our replacement checkpoint.
        yield False
        return
    set_wal_autocheckpoint(conn, 0)
    try:
        yield True
    finally:
        try:
            set_wal_autocheckpoint(conn, threshold)
        except sqlite3.OperationalError as exc:
            if getattr(exc, 'sqlite_errorcode', None) != sqlite3.SQLITE_INTERRUPT:
                raise
            # The activity progress handler interrupts once per cancellation scope. Restore
            # connection policy even if cancellation first arrives just after durable commit.
            set_wal_autocheckpoint(conn, threshold)


def checkpoint_wal(path):
    """Best effort after publication. A failure cannot undo or discredit a durable commit.

    PASSIVE does not wait for readers/writers. When all frames checkpoint cleanly and the
    on-disk WAL exceeds WAL_TRUNCATE_THRESHOLD_BYTES, attempt a non-blocking TRUNCATE
    so the WAL file does not remain permanently pinned at its high-water mark.
    """
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0,
                                     factory=DiagnosticConnection)) as conn:
            conn.execute(f'PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT_BYTES}')
            result = passive_wal_checkpoint(conn)
            if result is not None:
                busy, log_frames, checkpointed = result
                if busy == 0 and log_frames == checkpointed and wal_file_size(path) >= WAL_TRUNCATE_THRESHOLD_BYTES:
                    result = conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                elif busy or checkpointed < log_frames:
                    log.debug('Post-publication WAL checkpoint incomplete: busy=%d log=%d checkpointed=%d',
                              busy, log_frames, checkpointed)
            return result
    except (sqlite3.Error, TimeoutError):
        log.warning('Post-publication WAL checkpoint deferred', exc_info=True)
        return None
