"""Let app-owned playlists use the same folders, recipes and canvas storage."""
from ..schema_contract import MigrationError


NAME = 'app_owned_playlist_scopes'
REPLACEMENTS = (
    ('provider_playlist_id TEXT NOT NULL', 'provider_playlist_id TEXT'),
    ("kind IN ('shared','account','legacy')", "kind IN ('shared','account','legacy','app')"),
)
CONSTRAINT = "CHECK((kind='app' AND provider_playlist_id IS NULL) OR (kind<>'app' AND provider_playlist_id IS NOT NULL))"
GUARDS = ('playlists_scope_insert', 'playlists_scope_update')
REVISION_TRIGGERS = (
    'playlist_revision_playlist_items_delete',
    'playlist_revision_playlist_items_insert',
    'playlist_revision_playlist_items_update',
    'playlist_revision_playlists_delete',
    'playlist_revision_playlists_insert',
    'playlist_revision_playlists_update',
)
APP_OWNER = "((s.kind='app' AND NEW.account_id IS NULL) OR "
OLD_PLAYLIST_CONSTRAINT = 'CHECK((account_id IS NULL)=(playlist_scope_id IS NULL))'
PLAYLIST_CONSTRAINT = 'CHECK(account_id IS NULL OR playlist_scope_id IS NOT NULL)'


def install(conn, _context):
    sql, = conn.execute("SELECT sql FROM sqlite_schema WHERE name='playlist_scopes'").fetchone()
    for old, new in REPLACEMENTS:
        if sql.count(old) != 1:
            raise MigrationError('Unexpected playlist scope definition')
        sql = sql.replace(old, new, 1)
    sql = sql[:-1] + ',' + CONSTRAINT + ')'
    # These changes relax constraints without changing the physical row format.
    # Preserve the scope rows and the many references to them in place.
    version, = conn.execute('PRAGMA main.schema_version').fetchone()
    playlist_sql, = conn.execute("SELECT sql FROM sqlite_schema WHERE name='playlists'").fetchone()
    if playlist_sql.count(OLD_PLAYLIST_CONSTRAINT) != 1:
        raise MigrationError('Unexpected playlist scope membership constraint')
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute("UPDATE sqlite_schema SET sql=? WHERE name='playlist_scopes'", (sql,))
        conn.execute("UPDATE sqlite_schema SET sql=? WHERE name='playlists'",
                     (playlist_sql.replace(OLD_PLAYLIST_CONSTRAINT, PLAYLIST_CONSTRAINT, 1),))
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')
    for name in GUARDS:
        sql, = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
        conn.execute(f'DROP TRIGGER {name}')
        conn.execute(sql.replace('((NEW.is_current=0', APP_OWNER + '(NEW.is_current=0', 1))
    for name in REVISION_TRIGGERS:
        sql, = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
        # Library revisions are keyed by an account ID. App-owned playlists
        # have no account, so their edits cannot contribute an account revision.
        revised = (sql.replace('WHERE OLD.playlist_scope_id IS NOT NULL',
                               'WHERE OLD.playlist_scope_id IS NOT NULL AND OLD.account_id IS NOT NULL')
                     .replace('WHERE NEW.playlist_scope_id IS NOT NULL',
                              'WHERE NEW.playlist_scope_id IS NOT NULL AND NEW.account_id IS NOT NULL')
                     .replace('AND playlist_scope_id IS NOT NULL',
                              'AND playlist_scope_id IS NOT NULL AND account_id IS NOT NULL'))
        if revised == sql:
            raise MigrationError('Unexpected playlist revision trigger')
        conn.execute(f'DROP TRIGGER {name}')
        conn.execute(revised)
    conn.execute("INSERT INTO playlist_scopes(id,provider_playlist_id,kind,allow_multiple_versions) "
                 "SELECT '@playlist:'||id,NULL,'app',allow_multiple_versions FROM playlists "
                 'WHERE account_id IS NULL AND playlist_scope_id IS NULL')
    immutable, = conn.execute("SELECT sql FROM sqlite_schema WHERE name='playlists_membership_update'").fetchone()
    conn.execute('DROP TRIGGER playlists_membership_update')
    conn.execute("UPDATE playlists SET playlist_scope_id='@playlist:'||id "
                 'WHERE account_id IS NULL AND playlist_scope_id IS NULL')
    conn.execute(immutable)


def validate(conn):
    sql, = conn.execute("SELECT sql FROM sqlite_schema WHERE name='playlist_scopes'").fetchone()
    from .playlist_mirror_storage import SCOPE_CHECK, APP_GUARD
    if any(new not in sql for _, new in REPLACEMENTS) or not any(
            check in sql for check in (CONSTRAINT, SCOPE_CHECK)):
        raise MigrationError('App-owned playlist scope storage is missing')
    has_history = conn.execute("SELECT 1 FROM sqlite_schema WHERE name='schema_changes'").fetchone() is not None
    if not (has_history and conn.execute(
        "SELECT 1 FROM schema_changes WHERE name='remove_domain_integrity_guards'"
    ).fetchone()):
        for name in GUARDS:
            row = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
            if row is None or not any(guard in row[0] for guard in (APP_OWNER, APP_GUARD)):
                raise MigrationError('App-owned playlist scope guard is missing')
    if has_history and conn.execute(
        "SELECT 1 FROM schema_changes WHERE name='playlist_scope_state_cutover'"
    ).fetchone():
        return
    for name in REVISION_TRIGGERS:
        row = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
        if row is None or 'account_id IS NOT NULL' not in row[0]:
            raise MigrationError('App-owned playlist revision filter is missing')
