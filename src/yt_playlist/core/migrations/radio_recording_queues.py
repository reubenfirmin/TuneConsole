"""Allow recording queues without a provider video or provider account."""
from ..schema_contract import MigrationError


NAME = 'radio_recording_queues'
GUARDS = ('radio_session_scope_insert', 'radio_session_scope_update')
QUEUE_GUARDS = ('radio_queue_subject_insert', 'radio_queue_subject_update')
OLD_SUBJECT = 'WHEN NOT EXISTS(SELECT 1 FROM track_sources WHERE video_id=NEW.video_id AND recording_id=NEW.recording_id)'
SUBJECT = 'WHEN NEW.video_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM track_sources WHERE video_id=NEW.video_id AND recording_id=NEW.recording_id)'
OLD_SCOPE = "(s.kind='shared' OR (s.kind='account' AND s.account_id=NEW.account_id))"
SCOPE = "((s.kind='app' AND NEW.account_id IS NULL) OR s.kind='shared' OR (s.kind='account' AND s.account_id=NEW.account_id))"
REPLACEMENTS = {
    'radio_queue_items': ('video_id TEXT NOT NULL REFERENCES track_sources(video_id)',
                          'video_id TEXT REFERENCES track_sources(video_id)'),
    'radio_sessions': ("status<>'reserved' AND account_id IS NOT NULL AND revision IS NOT NULL",
                       "status<>'reserved' AND revision IS NOT NULL"),
}


def install(conn, _context):
    # Only relax declarations; existing queue rows and their references retain
    # their identity. This does not convert or retire installed checkpoints.
    declarations = {}
    for table, (old, new) in REPLACEMENTS.items():
        sql, = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (table,)).fetchone()
        if sql.count(old) != 1:
            raise MigrationError('Unexpected Radio queue declaration: ' + table)
        declarations[table] = sql.replace(old, new, 1)
    version, = conn.execute('PRAGMA main.schema_version').fetchone()
    conn.execute('PRAGMA writable_schema=ON')
    try:
        for table, sql in declarations.items():
            conn.execute('UPDATE sqlite_schema SET sql=? WHERE name=?', (sql, table))
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')
    for name in GUARDS:
        sql, = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
        if sql.count(OLD_SCOPE) != 1:
            raise MigrationError('Unexpected Radio scope guard: ' + name)
        conn.execute(f'DROP TRIGGER {name}')
        conn.execute(sql.replace(OLD_SCOPE, SCOPE, 1))
    for name in QUEUE_GUARDS:
        sql, = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
        if sql.count(OLD_SUBJECT) != 1:
            raise MigrationError('Unexpected Radio recording guard: ' + name)
        conn.execute(f'DROP TRIGGER {name}')
        conn.execute(sql.replace(OLD_SUBJECT, SUBJECT, 1).replace('AND video_id=NEW.video_id))',
                                                               'AND video_id IS NEW.video_id))'))


def validate(conn):
    for table, (_, new) in REPLACEMENTS.items():
        row = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (table,)).fetchone()
        if row is None or new not in row[0]:
            raise MigrationError('Recording Radio queue declaration is missing: ' + table)
    if conn.execute("SELECT 1 FROM schema_changes WHERE name='remove_domain_integrity_guards'").fetchone():
        return
    for name in GUARDS:
        sql, = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
        if SCOPE not in sql:
            raise MigrationError('Recording Radio scope guard is missing: ' + name)
    for name in QUEUE_GUARDS:
        sql, = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
        if SUBJECT not in sql:
            raise MigrationError('Recording Radio subject guard is missing: ' + name)
