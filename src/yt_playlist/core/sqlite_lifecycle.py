"""SQLite operations used to configure, pin and inspect database connections."""
from contextlib import closing, contextmanager
import logging
import sqlite3

logger = logging.getLogger(__name__)


def enable_foreign_keys(conn):
    conn.execute('PRAGMA foreign_keys = ON')


def configure_connection_pragmas(conn, *, file_backed=False, read_only=False):
    if not read_only:
        enable_foreign_keys(conn)
    conn.execute('PRAGMA temp_store=MEMORY')
    conn.execute('PRAGMA cache_size=-16384')
    if file_backed:
        conn.execute('PRAGMA mmap_size=268435456')


def enable_wal(conn):
    wal = conn.execute('PRAGMA journal_mode=WAL').fetchone()[0].lower() == 'wal'
    if wal and conn.execute('PRAGMA synchronous').fetchone()[0] != 0:
        conn.execute('PRAGMA synchronous=NORMAL')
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


@contextmanager
def coordinate_updates(conn, owners):
    """Relocate verified files without treating their coordinates as new input.

    The caller owns the restore transaction and changes only file coordinates.
    Restoring the exact trigger definitions in that transaction preserves both
    publication guards and dependency capture, including after rollback.
    """
    if not conn.in_transaction:
        raise ValueError('Coordinate relocation requires a restore transaction')
    guards = []
    for owner in sorted(set(owners)):
        for name, sql in conn.execute(
                "SELECT name,sql FROM main.sqlite_schema WHERE type='trigger' AND tbl_name=?",
                (owner,)).fetchall():
            if 'UPDATE' in sql.upper().split(' ON ')[0]:
                guards.append(sql)
                conn.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
    try:
        yield
    finally:
        for sql in guards:
            conn.execute(sql)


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


def record_storage_details(conn, detail):
    # Bypass diagnostic cursors so a failed probe cannot recurse into logging.
    with conn._sqlite_lock:
        with closing(sqlite3.Connection.execute(conn, 'PRAGMA database_list')) as cursor:
            detail['databases'] = [tuple(row) for row in cursor]
        detail['limits'] = {}
        for name in ('page_size', 'page_count', 'max_page_count', 'temp_store', 'journal_mode'):
            with closing(sqlite3.Connection.execute(conn, 'PRAGMA main.' + name)) as cursor:
                detail['limits'][name] = cursor.fetchone()[0]
