"""Current-release bootstrap and ordinary, bounded schema changes."""
import time
from dataclasses import dataclass

from yt_playlist.core.schema_contract import MigrationError

from .. import destination_schema

# The numbered history is retained as release metadata only.
RELEASE_VERSION = 107


@dataclass(frozen=True)
class Context:
    now: float


def release_version(conn, changes):
    if changes < destination_schema.RELEASE_CHANGE:
        raise MigrationError('This database predates the v0.1.23 schema baseline')
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='schema_migrations'").fetchone():
        raise MigrationError('Retired numbered migration history remains')
    return RELEASE_VERSION


def validate_version(conn, version, *, foreign_keys=True, data=True):
    from . import current
    if version != RELEASE_VERSION:
        raise MigrationError('This installed layout requires reinitialization')
    current.validate(conn, foreign_keys=foreign_keys, data=data)


def _release_changes(conn):
    """Read and validate the regular change ledger."""
    from . import regular
    from ..schema_contract import tokens
    row = conn.execute("SELECT type,sql FROM sqlite_schema WHERE name='schema_changes'").fetchone()
    if row is None:
        return 0
    if row[0] != 'table' or tokens(row[1]) != tokens(regular.HISTORY_SQL):
        raise MigrationError('Incompatible schema_changes layout')
    rows = conn.execute('SELECT version,name,applied_at FROM schema_changes ORDER BY version').fetchall()
    if len(rows) > len(regular.CHANGES):
        raise MigrationError('Database schema is newer than this application')
    if any(row[0] != item.version or row[1] != item.name or not isinstance(row[2], (int, float))
           for row, item in zip(rows, regular.CHANGES)):
        raise MigrationError('Migration history is not the supported contiguous prefix')
    return len(rows)


def _initialize(conn, clock):
    from . import current, regular, schema_bootstrap
    from .registry import MIGRATIONS
    schema_bootstrap.bootstrap(conn, MIGRATIONS, regular.CHANGES, clock(), validation=current.validate)


def _empty(conn):
    return conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' "
                        "AND name NOT GLOB 'sqlite_*' LIMIT 1").fetchone() is None


def migrate(conn, *, clock=time.time):
    from . import current, regular
    from yt_playlist.repos.schema_inspection import reuse_objects, reuse_tables
    if conn.in_transaction:
        raise MigrationError('Cannot migrate with an outstanding caller transaction')
    planned = [[change.version, change.name] for change in regular.CHANGES]
    if planned != destination_schema.definition()['regular_history']:
        raise MigrationError('The shipped destination definition does not match the regular schema registry')
    try:
        with reuse_tables(conn) as inspections:
            conn.execute('BEGIN')
            if not _empty(conn):
                with reuse_objects(conn):
                    changes = current.validate(conn, foreign_keys=False, data=False)
                conn.rollback()
                if changes < len(regular.CHANGES):
                    regular.migrate(conn, clock=clock)
                    from yt_playlist.core.sqlite_lifecycle import compact_sparse_database
                    compact_sparse_database(conn)
                return False
            conn.rollback()
            from yt_playlist.core.sqlite_lifecycle import enable_incremental_auto_vacuum
            enable_incremental_auto_vacuum(conn)
            conn.execute('BEGIN IMMEDIATE')
            inspections.refresh()
            # Recheck under the write reservation in case another startup won.
            if not _empty(conn):
                conn.rollback()
                return migrate(conn, clock=clock)
            _initialize(conn, clock)
            conn.commit()
            return False
    except BaseException:
        conn.rollback()
        raise
