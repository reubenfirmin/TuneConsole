"""Maintain source projections and retirement inside repository writes."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_source_projection_triggers'
NAMES = ('recording_mix_selection_insert', 'recording_mix_selection_update', 'recording_mix_selection_delete',
         'album_source_reassociation', 'remove_entry_id_runtime_selection', 'remove_recording_id_runtime_selection')


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete source projection trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit source projection triggers remain')
