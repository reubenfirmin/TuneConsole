"""Current-release bootstrap and ordinary, bounded schema changes."""
import time
from dataclasses import dataclass
from typing import Callable

from yt_playlist.core.schema_contract import MigrationError

from .. import destination_schema
from . import rebuild_history

# The numbered ledger shipped through v0.1.21 is retired by regular change 229.
RELEASE_VERSION = 107


@dataclass(frozen=True)
class Context:
    now: float
    prepared: object = None


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable | None = None
    rebuild_tables: bool = False


def history(conn, registry):
    table = conn.execute("SELECT type FROM sqlite_master WHERE name='schema_migrations'").fetchone()
    if table is None:
        return 0
    columns = conn.execute('PRAGMA table_info(schema_migrations)').fetchall()
    if (table[0] != 'table' or [(r[1], r[2].upper(), r[3], r[5]) for r in columns] !=
            [('version', 'INTEGER', 0, 1), ('name', 'TEXT', 1, 0), ('applied_at', 'REAL', 1, 0)]):
        raise MigrationError('Incompatible schema_migrations layout')
    rows = conn.execute('SELECT version,name,applied_at FROM schema_migrations ORDER BY version').fetchall()
    if len(rows) > len(registry):
        raise MigrationError('Database schema is newer than this application')
    for row, migration in zip(rows, registry):
        if row[0] != migration.version or row[1] != migration.name or not isinstance(row[2], (int, float)):
            raise MigrationError('Migration history is not the supported contiguous prefix')
    return len(rows)


def release_version(conn, changes):
    """A validated retirement entry supersedes the frozen release ledger."""
    from .registry import MIGRATIONS
    from .regular import NUMBERED_RETIREMENT_CHANGE

    if changes >= NUMBERED_RETIREMENT_CHANGE:
        rebuild_history.validate_numbered_retirement(conn)
        return RELEASE_VERSION
    version = history(conn, MIGRATIONS)
    if changes >= destination_schema.RELEASE_CHANGE and version != RELEASE_VERSION:
        raise MigrationError('Released database has incomplete numbered migration history')
    return version


def validate_version(conn, version, *, foreign_keys=True, data=True):
    from . import current
    if version != RELEASE_VERSION:
        raise MigrationError('This installed layout requires reinitialization')
    current.validate(conn, foreign_keys=foreign_keys, data=data)


def _release_changes(conn, changes=None):
    """Read and validate the regular change ledger."""
    from . import regular
    from ..schema_contract import tokens
    row = conn.execute("SELECT type,sql FROM sqlite_schema WHERE name='schema_changes'").fetchone()
    if row is None:
        return 0
    if row[0] != 'table' or tokens(row[1]) != tokens(regular.HISTORY_SQL):
        raise MigrationError('Incompatible schema_changes layout')
    return history_table(conn, 'schema_changes', regular.CHANGES if changes is None else changes)


def history_table(conn, table, registry):
    rows = conn.execute('SELECT version,name,applied_at FROM '+table+' ORDER BY version').fetchall()
    if len(rows) > len(registry):
        raise MigrationError('Database schema is newer than this application')
    if any(row[0] != item.version or row[1] != item.name or not isinstance(row[2], (int, float))
           for row, item in zip(rows, registry)):
        raise MigrationError('Migration history is not the supported contiguous prefix')
    return len(rows)


def _initialize(conn, clock):
    from . import current, regular, schema_bootstrap
    from .registry import MIGRATIONS
    schema_bootstrap.bootstrap(conn, MIGRATIONS, regular.CHANGES, clock(), validation=current.validate)
    regular.validate(conn)


def _empty(conn):
    return conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' "
                        "AND name NOT GLOB 'sqlite_*' LIMIT 1").fetchone() is None


def migrate(conn, *, registry=None, clock=time.time, prepare_change=None):
    from . import regular
    from .registry import MIGRATIONS
    from yt_playlist.repos.schema_inspection import reuse_objects, reuse_tables
    if registry is not None and tuple(registry) != MIGRATIONS:
        raise MigrationError('Historical migration replay has been retired')
    if conn.in_transaction:
        raise MigrationError('Cannot migrate with an outstanding caller transaction')
    planned = [[change.version, change.name] for change in regular.CHANGES]
    if planned != destination_schema.definition()['regular_history'][:len(planned)]:
        raise MigrationError('The shipped destination definition does not match the regular schema registry')
    try:
        with reuse_tables(conn) as inspections:
            conn.execute('BEGIN')
            if not _empty(conn):
                changes = _release_changes(conn)
                if changes < destination_schema.RELEASE_CHANGE:
                    raise MigrationError('This database predates the v0.1.21 schema baseline')
                version = release_version(conn, changes)
                with reuse_objects(conn):
                    validate_version(conn, version, foreign_keys=False, data=False)
                    regular.validate(conn)
                conn.rollback()
                if changes < len(regular.CHANGES):
                    regular.migrate(conn, clock=clock, prepare_change=prepare_change)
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
                return migrate(conn, clock=clock, prepare_change=prepare_change)
            _initialize(conn, clock)
            conn.commit()
            return False
    except BaseException:
        conn.rollback()
        raise
