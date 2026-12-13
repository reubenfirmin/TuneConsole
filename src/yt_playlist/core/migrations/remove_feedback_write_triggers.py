"""Feedback repositories resolve subjects and publish refresh requests explicitly."""
from .. import destination_schema
from ..schema_contract import MigrationError
from . import consolidate_schema_triggers

NAME = 'remove_feedback_write_triggers'
NAMES = ('rec_capture_rec_feedback_insert', 'rec_capture_rec_feedback_update',
         'rec_capture_rec_feedback_delete', 'rec_capture_feedback_provenance', 'feedback_subject')


def predecessor(statements):
    """Reconstruct C310 trigger definitions only for installed-schema admission."""
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name] if name == 'feedback_subject'
                          else definitions[name].partition('BEGIN ')[0] + consolidate_schema_triggers._SINGLE_REFRESH
                          for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete feedback trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit feedback write triggers remain')
