"""Move operation recovery ownership publication into repositories."""
from .. import destination_schema
from ..schema_contract import MigrationError
from .consolidate_schema_triggers import CONSOLIDATED_TRIGGERS

NAME = 'remove_recovery_operation_triggers'
NAMES = tuple(f'collection_recovery_changed_{table}_{event}'
              for table in ('actions', 'action_steps', 'playlist_scopes', 'radio_sessions', 'road_trip_recipes')
              for event in ('insert', 'update', 'delete'))


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    definitions.update(CONSOLIDATED_TRIGGERS)
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete operation recovery trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit operation recovery triggers remain')
