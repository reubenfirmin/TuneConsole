"""Retire classifier estimates explicitly with their source-link updates."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_classifier_retirement_triggers'
NAMES = ('acousticbrainz_classifiers_changed', 'acousticbrainz_classifiers_deleted')


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete classifier retirement trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit classifier retirement triggers remain')
