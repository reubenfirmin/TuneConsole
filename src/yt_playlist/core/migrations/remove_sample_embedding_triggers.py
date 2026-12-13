"""Publish sample changes and retire embeddings in their owning repositories."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_sample_embedding_triggers'
NAMES = ('sample_attributes_insert', 'sample_attributes_update', 'sample_attributes_delete',
         'retire_artist_embedding_files_insert', 'retire_artist_embedding_files_update', 'retire_recording_outputs')


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete sample and embedding trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit sample and embedding triggers remain')
