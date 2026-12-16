"""Validate canonical owners and one embedding basis in repository publications."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_embedding_publication_guards'
NAMES = tuple(f'{kind}_embedding_files_{rule}_{event}' for kind in ('recording', 'artist')
              for rule in ('basis', 'owner') for event in ('insert', 'update'))


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete embedding publication trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit embedding publication triggers remain')
