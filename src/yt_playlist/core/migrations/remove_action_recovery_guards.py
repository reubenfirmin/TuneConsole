"""Remove action recovery guards after repository cutover."""
from .. import destination_schema
from ..schema_contract import MigrationError

NAME = 'remove_action_recovery_guards'
NAMES = (
    'action_created_scope_insert',
    'action_created_scope_update',
    'action_history_delete',
    'action_identity',
    'action_reviewed_draft_insert',
    'action_reviewed_draft_update',
    'action_status_transition',
    'action_step_backup',
    'action_step_completion',
    'action_step_creation',
    'action_step_identity',
    'action_step_transition',
    'action_target_agreement_insert',
    'action_target_agreement_update',
    'action_target_immutable',
)


def predecessor(statements):
    definitions = {sql.split()[2]: sql for sql in destination_schema.release_definition()['statements']
                   if sql.startswith('CREATE TRIGGER ')}
    from . import action_app_mirror_target, action_history_retention
    definitions['action_history_delete'] = definitions['action_history_delete'].replace(
        action_history_retention.OLD_CLAUSE, action_history_retention.NEW_CLAUSE, 1)
    definitions['action_identity'] = definitions['action_identity'].replace(
        ' OR NEW.parent_action_id IS NOT OLD.parent_action_id', '', 1)
    for name in action_app_mirror_target.TRIGGERS:
        definitions[name] = definitions[name].replace(
            action_app_mirror_target.OLD_SCOPE_RULE, action_app_mirror_target.SCOPE_RULE, 1)
    return (*statements, *(definitions[name] for name in NAMES))


def install(conn, _context):
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(NAMES) <= present:
        raise MigrationError('Incomplete action recovery guards inventory')
    for name in NAMES:
        conn.execute(f'DROP TRIGGER "{name}"')


def validate(conn):
    if set(NAMES) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Implicit action recovery guards remain')
