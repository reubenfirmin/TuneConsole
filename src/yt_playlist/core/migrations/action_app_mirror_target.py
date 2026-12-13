"""Permit recovery actions to identify an app-owned YouTube mirror."""

from ..schema_contract import MigrationError


NAME = 'action_app_mirror_target'
OLD_SCOPE_RULE = "((s.kind='shared' AND s.account_id IS NULL) OR (s.kind='account' AND s.account_id=NEW.account_id))"
SCOPE_RULE = ("((s.kind='shared' AND s.account_id IS NULL) OR "
              "(s.kind='account' AND s.account_id=NEW.account_id) OR "
              "(s.kind='app' AND s.account_id IS NULL AND EXISTS(SELECT 1 FROM playlists m "
              "WHERE m.playlist_scope_id=s.id AND m.account_id=NEW.account_id)))")
TRIGGERS = ('action_target_agreement_insert', 'action_target_agreement_update')


def install(conn, _context):
    for name in TRIGGERS:
        row = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
        if row is None or row[0].count(OLD_SCOPE_RULE) != 1:
            raise MigrationError('Unexpected action target scope rule')
        conn.execute(f'DROP TRIGGER {name}')
        conn.execute(row[0].replace(OLD_SCOPE_RULE, SCOPE_RULE, 1))


def validate(conn):
    if conn.execute("SELECT 1 FROM schema_changes WHERE name='remove_action_recovery_guards'").fetchone():
        return
    for name in TRIGGERS:
        row = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
        if row is None or SCOPE_RULE not in row[0]:
            raise MigrationError('App-owned mirror action targets are unavailable')
