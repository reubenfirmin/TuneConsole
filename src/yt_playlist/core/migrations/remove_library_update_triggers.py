"""Library writers publish flags and preparation requests explicitly."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_library_update_triggers'
PREFIXES = ('recording_library_', 'library_scope_')


def predecessor(statements):
    """Retain the frozen trigger definitions solely for admitting older installs."""
    removed = tuple(sql for sql in destination_schema.release_definition()['statements']
                    if sql.startswith(tuple('CREATE TRIGGER ' + prefix for prefix in PREFIXES)))
    if len(removed) != 51:
        raise MigrationError('Incomplete historical Library trigger definitions')
    return (*statements, *removed)


def install(conn, _context):
    names = [row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")
             if row[0].startswith(PREFIXES)]
    if len(names) != 51:
        raise MigrationError('Unexpected Library trigger inventory')
    for name in names:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if any(row[0].startswith(PREFIXES) for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")):
        raise MigrationError('Implicit Library update triggers remain')
