"""SQLite operations used to configure, pin and inspect database connections."""
from contextlib import closing
import logging
from pathlib import Path
from yt_playlist.core import sqlite as sqlite3

logger = logging.getLogger(__name__)
JOURNAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024
WAL_TRUNCATE_THRESHOLD_BYTES = 32 * 1024 * 1024
WAL_AUTOCHECKPOINT_PAGES = WAL_TRUNCATE_THRESHOLD_BYTES // 4096


def enable_foreign_keys(conn):
    conn.execute('PRAGMA foreign_keys = ON')


def configure_connection_pragmas(conn, *, file_backed=False, read_only=False):
    if not read_only:
        enable_foreign_keys(conn)
    conn.execute('PRAGMA temp_store=MEMORY')
    conn.execute('PRAGMA cache_size=-16384')
    if file_backed:
        conn.execute('PRAGMA mmap_size=268435456')
        if not read_only:
            conn.execute(f'PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT_BYTES}')


def enable_wal(conn):
    wal = conn.execute('PRAGMA journal_mode=WAL').fetchone()[0].lower() == 'wal'
    if wal:
        if conn.execute('PRAGMA synchronous').fetchone()[0] != 0:
            conn.execute('PRAGMA synchronous=NORMAL')
        conn.execute(f'PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT_BYTES}')
        page_size = conn.execute('PRAGMA page_size').fetchone()[0] or 4096
        set_wal_autocheckpoint(conn, max(1000, WAL_TRUNCATE_THRESHOLD_BYTES // page_size))
    return wal


def enable_incremental_auto_vacuum(conn):
    """Enable incremental auto-vacuum on an empty database before tables exist."""
    if conn.in_transaction:
        return False
    if conn.execute('PRAGMA auto_vacuum').fetchone()[0] == 2:
        return True
    conn.execute('PRAGMA auto_vacuum = INCREMENTAL')
    return conn.execute('PRAGMA auto_vacuum').fetchone()[0] == 2


def ensure_incremental_auto_vacuum(conn):
    """One-time in-place VACUUM to activate incremental auto-vacuum on legacy DBs."""
    if conn.in_transaction or conn.execute('PRAGMA query_only').fetchone()[0]:
        return False
    if conn.execute('PRAGMA auto_vacuum').fetchone()[0] == 2:
        return False
    try:
        conn.execute('PRAGMA auto_vacuum = INCREMENTAL')
        conn.execute('VACUUM')
    except sqlite3.OperationalError:
        logger.warning('Skipped one-time VACUUM to enable incremental auto-vacuum', exc_info=True)
        return False
    return conn.execute('PRAGMA auto_vacuum').fetchone()[0] == 2


def incremental_vacuum(conn, *, pages=256):
    """Reclaim up to `pages` free pages back to the OS in a bounded step."""
    if conn.in_transaction or conn.execute('PRAGMA query_only').fetchone()[0]:
        return {'reclaimed': 0, 'remaining': 0, 'pending': False}
    if conn.execute('PRAGMA auto_vacuum').fetchone()[0] != 2:
        return {'reclaimed': 0, 'remaining': 0, 'pending': False}
    before = conn.execute('PRAGMA freelist_count').fetchone()[0]
    if before <= 0:
        return {'reclaimed': 0, 'remaining': 0, 'pending': False}
    batch = max(1, int(pages))
    conn.execute(f'PRAGMA incremental_vacuum({batch})').fetchall()
    after = conn.execute('PRAGMA freelist_count').fetchone()[0]
    reclaimed = max(0, before - after)
    return {'reclaimed': reclaimed, 'remaining': after, 'pending': reclaimed > 0 and after > 0}


def sparse_page_stats(conn):
    """Inspect freelist and interior unused bytes when supported by SQLite."""
    page_size = conn.execute('PRAGMA page_size').fetchone()[0] or 4096
    page_count = conn.execute('PRAGMA page_count').fetchone()[0] or 0
    freelist = conn.execute('PRAGMA freelist_count').fetchone()[0] or 0
    total_bytes = page_count * page_size
    unused_bytes = freelist * page_size
    try:
        row = conn.execute('SELECT COALESCE(SUM(unused),0), COALESCE(SUM(pgsize),0) FROM dbstat').fetchone()
        if row and row[1] > 0:
            unused_bytes = max(unused_bytes, int(row[0]) + freelist * page_size)
            total_bytes = int(row[1])
    except sqlite3.OperationalError:
        pass
    ratio = (unused_bytes / total_bytes) if total_bytes > 0 else 0.0
    return {'total_bytes': total_bytes, 'unused_bytes': unused_bytes,
            'freelist_pages': freelist, 'unused_ratio': ratio}


def compact_sparse_database(conn, *, min_reclaim_bytes=16 * 1024 * 1024, min_unused_ratio=0.18, busy_timeout_ms=50):
    """Run VACUUM when sparse B-tree pages exceed reclaim thresholds."""
    if conn.in_transaction or conn.execute('PRAGMA query_only').fetchone()[0]:
        return {'vacuumed': False, 'before_bytes': 0, 'after_bytes': 0}
    db_path = database_path(conn)
    if not db_path:
        return {'vacuumed': False, 'before_bytes': 0, 'after_bytes': 0}
    stats = sparse_page_stats(conn)
    before_bytes = stats['total_bytes']
    if stats['unused_bytes'] < min_reclaim_bytes and not (
            before_bytes >= min_reclaim_bytes and stats['unused_ratio'] >= min_unused_ratio):
        return {'vacuumed': False, 'before_bytes': before_bytes, 'after_bytes': before_bytes}
    prior_timeout = busy_timeout(conn)
    try:
        set_busy_timeout(conn, busy_timeout_ms)
        conn.execute('VACUUM')
    except sqlite3.OperationalError:
        logger.debug('Skipped sparse database VACUUM while busy', exc_info=True)
        return {'vacuumed': False, 'before_bytes': before_bytes, 'after_bytes': before_bytes}
    finally:
        set_busy_timeout(conn, prior_timeout)
    truncate_wal_checkpoint(conn, threshold_bytes=0, busy_timeout_ms=busy_timeout_ms)
    after_stats = sparse_page_stats(conn)
    after_bytes = after_stats['total_bytes']
    logger.info('Compacted sparse database pages: before=%.1f MiB after=%.1f MiB unused=%.1f MiB',
                before_bytes / (1024 * 1024), after_bytes / (1024 * 1024),
                stats['unused_bytes'] / (1024 * 1024))
    return {'vacuumed': True, 'before_bytes': before_bytes, 'after_bytes': after_bytes}


def enable_query_only(conn):
    conn.execute('PRAGMA query_only=ON')


def configure_workspace(conn):
    conn.execute('PRAGMA cache_size=-1024')
    conn.execute('PRAGMA temp_store=FILE')
    conn.execute('PRAGMA mmap_size=0')


def database_path(conn):
    return conn.execute('PRAGMA database_list').fetchone()[2]


def data_version(conn):
    return conn.execute('PRAGMA main.data_version').fetchone()[0]


def schema_version(conn):
    return conn.execute('PRAGMA main.schema_version').fetchone()[0]


def begin_read(conn):
    conn.execute('BEGIN')


def pin_schema_view(conn):
    begin_read(conn)
    conn.execute('SELECT rootpage FROM sqlite_schema LIMIT 1').fetchone()


def establish_committed_view(conn, *, pinned):
    if pinned and not conn.in_transaction:
        begin_read(conn)
    # Beginning a deferred transaction selects its view on the first read.
    conn.execute('SELECT 1 FROM settings LIMIT 1').fetchone()


def prepare_snapshot_read_functions(conn):
    # SQLite 3.40 reports schema writes on first use of these read-only
    # modules. Resolve the temp names before installing the authorizer.
    conn.execute("SELECT 1 FROM temp.json_each('[]'), temp.json_tree('[]') LIMIT 0").fetchall()


def begin_write(conn):
    conn.execute('BEGIN IMMEDIATE')


def reserve_joined_writer(conn):
    # A harmless write acquires SQLite's reservation in a deferred transaction.
    conn.execute('UPDATE main.settings SET value=value WHERE 0')


def begin_atomic_savepoint(conn):
    conn.execute('SAVEPOINT tuneconsole_atomic_unit')


def release_atomic_savepoint(conn):
    conn.execute('RELEASE SAVEPOINT tuneconsole_atomic_unit')


def rollback_atomic_savepoint(conn):
    conn.execute('ROLLBACK TO SAVEPOINT tuneconsole_atomic_unit')
    release_atomic_savepoint(conn)


def busy_timeout(conn):
    return conn.execute('PRAGMA busy_timeout').fetchone()[0]


def set_busy_timeout(conn, milliseconds):
    conn.execute(f'PRAGMA busy_timeout={int(milliseconds)}')


def wal_autocheckpoint(conn):
    return conn.execute('PRAGMA wal_autocheckpoint').fetchone()[0]


def set_wal_autocheckpoint(conn, pages):
    conn.execute(f'PRAGMA wal_autocheckpoint={int(pages)}')


def passive_wal_checkpoint(conn):
    return conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()


def wal_file_size(path):
    if not path:
        return 0
    wal_path = Path(str(path) + '-wal')
    try:
        return wal_path.stat().st_size
    except OSError:
        return 0


def truncate_wal_checkpoint(conn, *, threshold_bytes=WAL_TRUNCATE_THRESHOLD_BYTES, busy_timeout_ms=50):
    """Run a bounded PASSIVE + TRUNCATE checkpoint when the WAL exceeds threshold_bytes."""
    if conn.in_transaction or conn.execute('PRAGMA query_only').fetchone()[0]:
        return {'busy': 0, 'log': 0, 'checkpointed': 0, 'wal_bytes': 0, 'pending': False}
    db_path = database_path(conn)
    if not db_path:
        return {'busy': 0, 'log': 0, 'checkpointed': 0, 'wal_bytes': 0, 'pending': False}
    before_bytes = wal_file_size(db_path)
    if threshold_bytes > 0 and before_bytes < threshold_bytes:
        return {'busy': 0, 'log': 0, 'checkpointed': 0, 'wal_bytes': before_bytes, 'pending': False}
    conn.execute(f'PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT_BYTES}')
    busy, log_frames, checkpointed = passive_wal_checkpoint(conn)
    if busy == 0 and log_frames == checkpointed:
        prior_timeout = busy_timeout(conn)
        try:
            set_busy_timeout(conn, busy_timeout_ms)
            busy, log_frames, checkpointed = conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        finally:
            set_busy_timeout(conn, prior_timeout)
    after_bytes = wal_file_size(db_path)
    if before_bytes - after_bytes >= 16 * 1024 * 1024:
        logger.info('Truncated WAL checkpoint: before=%.1f MiB after=%.1f MiB busy=%d log=%d checkpointed=%d',
                    before_bytes / (1024 * 1024), after_bytes / (1024 * 1024), busy, log_frames, checkpointed)
    elif busy or after_bytes >= max(1, threshold_bytes):
        logger.debug('WAL checkpoint partial: before=%.1f MiB after=%.1f MiB busy=%d log=%d checkpointed=%d',
                     before_bytes / (1024 * 1024), after_bytes / (1024 * 1024), busy, log_frames, checkpointed)
    still_large = threshold_bytes > 0 and after_bytes >= threshold_bytes
    return {
        'busy': busy,
        'log': log_frames,
        'checkpointed': checkpointed,
        'wal_bytes': after_bytes,
        'pending': bool(still_large and (busy or log_frames > checkpointed)),
    }


def record_storage_details(conn, detail):
    # Bypass diagnostic cursors so a failed probe cannot recurse into logging.
    with conn._sqlite_lock:
        with closing(sqlite3.Connection.execute(conn, 'PRAGMA database_list')) as cursor:
            detail['databases'] = [tuple(row) for row in cursor]
        detail['limits'] = {}
        for name in ('page_size', 'page_count', 'max_page_count', 'temp_store', 'journal_mode'):
            with closing(sqlite3.Connection.execute(conn, 'PRAGMA main.' + name)) as cursor:
                detail['limits'][name] = cursor.fetchone()[0]
