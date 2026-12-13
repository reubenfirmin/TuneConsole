"""Allow 7-day undo retention to delete settled action history while still guarding live actions."""

from ..schema_contract import MigrationError

NAME = 'action_history_retention'
TRIGGER = 'action_history_delete'
OLD_WHEN = "WHEN OLD.kind<>'merge_draft'"
NEW_WHEN = "WHEN OLD.kind<>'merge_draft' AND OLD.status NOT IN ('executed','undone','failed','cancelled')"
OLD_CLAUSE = OLD_WHEN + ' BEGIN'
NEW_CLAUSE = NEW_WHEN + ' BEGIN'


def install(conn, _context):
    row = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (TRIGGER,)).fetchone()
    if row is None or NEW_WHEN in row[0] or row[0].count(OLD_CLAUSE) != 1:
        raise MigrationError('Unexpected action history delete rule')
    conn.execute(f'DROP TRIGGER {TRIGGER}')
    conn.execute(row[0].replace(OLD_CLAUSE, NEW_CLAUSE, 1))


def validate(conn):
    if conn.execute("SELECT 1 FROM schema_changes WHERE name='remove_action_recovery_guards'").fetchone():
        return
    row = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (TRIGGER,)).fetchone()
    if row is None or NEW_WHEN not in row[0]:
        raise MigrationError('Settled action history retention rule is unavailable')
