"""Publish selected-score and source-profile evidence changes explicitly."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_vibe_evidence_triggers'
NAMES = tuple(prefix + event for prefix in ('recording_vibes_joint_', 'rec_musical_sources_joint_profile_')
              for event in ('insert', 'update', 'delete'))


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete Vibe evidence trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit Vibe evidence triggers remain')
