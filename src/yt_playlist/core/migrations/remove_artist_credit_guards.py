"""Remove artist credit guards after repository cutover."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_artist_credit_guards'
NAMES = (
    'immutable_artist_credit',
    'immutable_credit_observation',
    'monotonic_credit_processing',
    'owned_artist_credit_members',
    'retained_artist_credit_identity',
    'retained_artist_credit_observation',
    'retained_artist_credit_replay',
)


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete artist credit guards inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit artist credit guards remain')
