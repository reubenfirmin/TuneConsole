"""Publish album evidence changes after complete repository operations."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_album_evidence_triggers'
NAMES = tuple(prefix + event for prefix in ('album_item_observations_joint_', 'album_occurrence_sources_joint_',
                                          'album_track_occurrences_joint_')
              for event in ('insert', 'update', 'delete')) + ('albums_joint_current',)


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete album evidence trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit album evidence triggers remain')
