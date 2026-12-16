"""Remove mix choice guards after repository cutover."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_mix_choice_guards'
NAMES = (
    'mix_choice_descriptors_genres',
    'mix_choice_descriptors_immutable',
    'mix_choice_menus_descriptor_insert',
    'mix_choice_menus_immutable',
    'mix_descriptor_retained',
)


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete mix choice guards inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit mix choice guards remain')
