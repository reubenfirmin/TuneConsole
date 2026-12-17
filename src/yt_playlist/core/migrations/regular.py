"""Incremental changes after the published v0.1.23 baseline."""
from dataclasses import dataclass
import time
from typing import Callable

from yt_playlist.repos.schema_inspection import reuse_objects, reuse_tables

from .. import destination_schema
from ..schema_contract import MigrationError
from .runner import Context, _release_changes, release_version


HISTORY_SQL = ('CREATE TABLE schema_changes (version INTEGER PRIMARY KEY,'
               'name TEXT NOT NULL,applied_at REAL NOT NULL)')


@dataclass(frozen=True)
class Change:
    version: int
    name: str
    apply: Callable | None = None
    validate: Callable | None = None


POST_RELEASE_CHANGES = ()
CHANGES = tuple(Change(*entry) for entry in destination_schema.release_definition()['regular_history']) + POST_RELEASE_CHANGES


def validate(conn):
    """Validate the complete released prefix and any later applied changes."""
    applied = _release_changes(conn)
    release_version(conn, applied)
    with reuse_objects(conn):
        for change in CHANGES[destination_schema.RELEASE_CHANGE:applied]:
            change.validate(conn)
    return applied


def migrate(conn, *, clock=time.time):
    """Commit each pending change and its history row together."""
    if conn.in_transaction:
        raise MigrationError('Cannot change schema with an outstanding caller transaction')
    from ..db_revisions import Revisions
    from . import current

    with reuse_tables(conn) as inspections:
        while True:
            try:
                conn.execute('BEGIN IMMEDIATE')
                inspections.refresh()
                with reuse_objects(conn):
                    applied = current.validate(conn, foreign_keys=False, data=False)
                if applied == len(CHANGES):
                    conn.rollback()
                    return
                Revisions.unbind(conn)
                change = CHANGES[applied]
                now = clock()
                change.apply(conn, Context(now))
                inspections.refresh()
                change.validate(conn)
                conn.execute('INSERT INTO schema_changes VALUES (?,?,?)', (change.version, change.name, now))
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
