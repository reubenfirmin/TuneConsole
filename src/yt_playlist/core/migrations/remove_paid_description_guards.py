"""Remove paid description guards after repository cutover."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_paid_description_guards'
NAMES = (
    'album_description_attempt_monotonic',
    'album_description_owner_immutable',
    'album_description_request_retained',
    'album_description_success_retained',
    'paid_description_usage_attempt',
    'paid_description_usage_immutable',
)


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    definitions['album_description_owner_immutable'] = definitions['album_description_owner_immutable'].replace(
        'policy_version', 'prompt_key')
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete paid description guards inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit paid description guards remain')
