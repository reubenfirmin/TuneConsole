"""Publish complete artist-credit replacements explicitly in their repositories."""
from .. import destination_schema
from ..schema_contract import MigrationError
from . import consolidate_schema_triggers

NAME = 'remove_artist_credit_triggers'
NAMES = tuple(prefix + event for prefix in ('rec_capture_entry_artists_', 'recording_metadata_credit_',
                                          'vibe_artists_') for event in ('insert', 'update', 'delete'))


def predecessor(statements):
    """Reconstruct C311 definitions only for installed-schema admission."""
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name].partition('BEGIN ')[0] + consolidate_schema_triggers._SINGLE_REFRESH
                          if name.startswith('rec_capture_') else definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete artist credit trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit artist credit triggers remain')
