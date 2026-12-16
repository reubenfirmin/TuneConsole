"""Honor SQLite's WAL page threshold outside the serving connection lock."""
from contextlib import closing, contextmanager, nullcontext
import logging
from yt_playlist.core import sqlite as sqlite3

from yt_playlist.core.db_diagnostics import DiagnosticConnection
from yt_playlist.core.sqlite_lifecycle import (
    JOURNAL_SIZE_LIMIT_BYTES,
    WAL_AUTOCHECKPOINT_PAGES,
    WAL_TRUNCATE_THRESHOLD_BYTES,
    passive_wal_checkpoint,
    set_wal_autocheckpoint,
    wal_autocheckpoint,
    wal_file_size,
)

log = logging.getLogger(__name__)


@contextmanager
def deferred_autocheckpoint(conn, enabled):
    """Yield the deferred page threshold and restore it before releasing the serving lock."""
    if not enabled:
        yield 0
        return
    threshold = wal_autocheckpoint(conn)
    if not threshold:
        # An explicitly disabled automatic policy also opts out of our replacement checkpoint.
        yield 0
        return
    set_wal_autocheckpoint(conn, 0)
    try:
        yield threshold
    finally:
        try:
            set_wal_autocheckpoint(conn, threshold)
        except sqlite3.OperationalError as exc:
            if getattr(exc, 'sqlite_errorcode', None) != sqlite3.SQLITE_INTERRUPT:
                raise
            # The activity progress handler interrupts once per cancellation scope. Restore
            # connection policy even if cancellation first arrives just after durable commit.
            set_wal_autocheckpoint(conn, threshold)


def _wal_checkpoint_due(path, pages):
    """Check whether the threshold frame belongs to the current WAL cycle.

    SQLite reuses the file after a checkpoint. On restart it changes the two
    salts that it copies into each new frame. File length alone counts old pages.
    See https://sqlite.org/fileformat2.html#walformat
    """
    try:
        with path.with_name(path.name + '-wal').open('rb', buffering=0) as wal:
            header = wal.read(32)
            if len(header) < 32:
                return False
            page_size = int.from_bytes(header[8:12], 'big')
            wal.seek(32 + (pages - 1) * (24 + page_size) + 8)
            return wal.read(8) == header[16:24]
    except FileNotFoundError:
        return False
    except OSError:
        # Let SQLite decide if a checkpoint is possible.
        return True


def checkpoint_wal(path, pages=WAL_AUTOCHECKPOINT_PAGES, *, timings=None):
    """Best effort after publication. A failure cannot undo or discredit a durable commit.

    PASSIVE does not wait for readers/writers. When all frames checkpoint cleanly and the
    on-disk WAL exceeds WAL_TRUNCATE_THRESHOLD_BYTES, attempt a non-blocking TRUNCATE
    so the WAL file does not remain permanently pinned at its high-water mark.
    """
    if not _wal_checkpoint_due(path, pages):
        return
    try:
        measure = timings.measure('checkpoint') if timings is not None else nullcontext()
        with measure, closing(sqlite3.connect(
                path.as_uri() + '?mode=rw', uri=True, timeout=0, factory=DiagnosticConnection)) as conn:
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
