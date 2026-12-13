"""Publish completed prepared-input changes from repositories."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_prepared_input_triggers'
NAMES = tuple(f'group_clock_prepared_recording_inputs_{event}' for event in ('insert', 'update', 'delete')) + (
    'group_clock_recordings_musical_profile', 'group_clock_recordings_musical_profile_delete',
    'prepared_recording_inputs_joint_metadata_insert', 'prepared_recording_inputs_joint_metadata_update',
    'prepared_recording_inputs_joint_metadata_delete', 'track_sources_joint_recording')


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete prepared input trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit prepared input triggers remain')
