"""Make repositories own immutable calculations and their retained provenance."""
from .. import destination_schema
from ..schema_contract import MigrationError
from . import vibe_version_removal

NAME = 'remove_vibe_calculation_guards'
NAMES = ('measurement_samples_insert', 'measurement_samples_update', 'measurements_immutable',
         'measurements_model_input_delete', 'predictions_immutable', 'predictions_provenance_expiry',
         'predictions_provenance_immutable')


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    definitions.update({sql.split()[2]: sql for sql in vibe_version_removal.grooming(
        (definitions['measurements_immutable'],)) if sql.startswith('CREATE TRIGGER ')})
    definitions['predictions_immutable'] = definitions['predictions_immutable'].replace(',policy_version_id', '')
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete Vibe calculation trigger inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit Vibe calculation triggers remain')
