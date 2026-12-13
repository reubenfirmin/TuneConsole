"""Queue native source and identifier work from complete repository writes."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_native_queue_triggers'
NAMES = ('musical_source_insert', 'musical_source_update', 'musical_link_insert', 'musical_link_delete',
         'acousticbrainz_vibe_identifier_insert', 'acousticbrainz_vibe_identifier_update',
         'acousticbrainz_vibe_identifier_delete')


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete native queue trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit native queue triggers remain')
