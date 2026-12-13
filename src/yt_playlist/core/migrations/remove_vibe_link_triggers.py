"""Publish provider-link evidence changes after complete repository writes."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_vibe_link_triggers'
NAMES = tuple('rec_musical_links_joint_metadata_' + event for event in ('insert', 'update', 'delete'))


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete provider-link evidence trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit provider-link evidence triggers remain')
