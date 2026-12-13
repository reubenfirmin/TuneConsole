"""Refresh album editorial work and dismiss discovery through owning repositories."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_album_work_triggers'
NAMES = ('album_note_inputs_changed', 'album_note_subject_changed', 'discovered_albums_delete')


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete album work trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit album work triggers remain')
