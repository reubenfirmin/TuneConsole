"""Publish complete Vibe accuracy input changes from their repositories."""
from ..schema_contract import MigrationError
from . import drop_dead_schema_columns, vibe_accuracy_revision, vibe_heuristic_cutover

NAME = 'remove_vibe_accuracy_triggers'
NAMES = tuple(vibe_accuracy_revision.TRIGGERS)


def predecessor(statements):
    """Restore C312 definitions only for installed-schema admission."""
    events = {**vibe_accuracy_revision.TRIGGERS, **vibe_heuristic_cutover.TRIGGERS}
    return (*statements, *(drop_dead_schema_columns.VIBE_HEAD_TRIGGER if name == 'vibe_accuracy_head'
                          else vibe_accuracy_revision.statement(name, events[name]) for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete Vibe accuracy trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit Vibe accuracy triggers remain')
