"""Let one ordered local playlist acquire a confirmed provider mirror in place."""

import json

from ..schema_contract import MigrationError


NAME = 'playlist_mirror_storage'
OLD_SCOPE_CHECK = "CHECK((kind='app' AND provider_playlist_id IS NULL) OR (kind<>'app' AND provider_playlist_id IS NOT NULL))"
SCOPE_CHECK = "CHECK(kind='app' OR provider_playlist_id IS NOT NULL)"
OLD_SCOPE_IDENTITY_GUARD = 'NEW.provider_playlist_id IS NOT OLD.provider_playlist_id'
SCOPE_IDENTITY_GUARD = (
    "(NEW.provider_playlist_id IS NOT OLD.provider_playlist_id AND NOT "
    "(OLD.kind='app' AND (OLD.provider_playlist_id IS NULL OR NEW.provider_playlist_id IS NULL)))"
)
OLD_APP_GUARD = "(s.kind='app' AND NEW.account_id IS NULL)"
APP_GUARD = "(s.kind='app' AND s.account_id IS NULL)"
OLD_MEMBERSHIP_GUARD = 'NEW.account_id IS NOT OLD.account_id'
MEMBERSHIP_GUARD = (
    "(NEW.account_id IS NOT OLD.account_id AND NOT (OLD.account_id IS NULL "
    "AND NEW.account_id IS NOT NULL AND EXISTS(SELECT 1 FROM playlist_scopes s "
    "WHERE s.id=OLD.playlist_scope_id AND s.kind='app')))"
)
OLD_OWNER_GUARD = '(p.account_id IS NULL)=(NEW.recording_id IS NOT NULL)'
OWNER_GUARD = ("((p.account_id IS NULL)=(NEW.recording_id IS NOT NULL) OR "
               "(NEW.recording_id IS NOT NULL AND EXISTS(SELECT 1 FROM playlist_scopes s "
               "WHERE s.id=p.playlist_scope_id AND s.kind IN ('app','shared'))))")
ITEM_COLUMNS = (
    "playback_source_policy TEXT CHECK(playback_source_policy IN ('auto','local','youtube'))",
    'source_pin_id INTEGER REFERENCES track_sources(id)',
)


def before_item_columns(sql):
    for column in ITEM_COLUMNS:
        sql = sql.replace(', ' + column, '', 1).replace('        ' + column + ',\n', '', 1)
    return sql
PLAYLIST_COLUMNS = (
    "mirror_baseline TEXT CHECK(mirror_baseline IS NULL OR json_type(mirror_baseline)='object')",
    "mirror_attempt TEXT CHECK(mirror_attempt IS NULL OR json_type(mirror_attempt)='object')",
    "local_revision TEXT",
)


def install(conn, _context):
    scope_sql, = conn.execute("SELECT sql FROM sqlite_schema WHERE name='playlist_scopes'").fetchone()
    if scope_sql.count(OLD_SCOPE_CHECK) != 1:
        raise MigrationError('Unexpected app playlist scope constraint')
    version, = conn.execute('PRAGMA main.schema_version').fetchone()
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute("UPDATE sqlite_schema SET sql=? WHERE name='playlist_scopes'",
                     (scope_sql.replace(OLD_SCOPE_CHECK, SCOPE_CHECK, 1),))
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')
    for name in ('playlists_scope_insert', 'playlists_scope_update'):
        sql, = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
        if sql.count(OLD_APP_GUARD) != 1:
            raise MigrationError('Unexpected app playlist ownership guard')
        conn.execute(f'DROP TRIGGER {name}')
        conn.execute(sql.replace(OLD_APP_GUARD, APP_GUARD, 1))
    name = 'immutable_playlist_scope_identity'
    sql, = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
    if sql.count(OLD_SCOPE_IDENTITY_GUARD) != 1:
        raise MigrationError('Unexpected durable playlist scope identity guard')
    conn.execute(f'DROP TRIGGER {name}')
    conn.execute(sql.replace(OLD_SCOPE_IDENTITY_GUARD, SCOPE_IDENTITY_GUARD, 1))
    name = 'playlists_membership_update'
    sql, = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
    if sql.count(OLD_MEMBERSHIP_GUARD) != 1:
        raise MigrationError('Unexpected playlist identity guard')
    conn.execute(f'DROP TRIGGER {name}')
    conn.execute(sql.replace(OLD_MEMBERSHIP_GUARD, MEMBERSHIP_GUARD, 1))
    for name in ('playlist_items_active_owner_insert', 'playlist_items_active_owner_update'):
        sql, = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
        if sql.count(OLD_OWNER_GUARD) != 1:
            raise MigrationError('Unexpected playlist occurrence ownership guard')
        conn.execute(f'DROP TRIGGER {name}')
        conn.execute(sql.replace(OLD_OWNER_GUARD, OWNER_GUARD, 1))
    prior_columns = {row[1] for row in conn.execute('PRAGMA table_info(playlist_items)')}
    if {column.split()[0] for column in ITEM_COLUMNS} & prior_columns:
        raise MigrationError(f'Unexpected playlist mirror item columns: {sorted(prior_columns)}')
    for column in ITEM_COLUMNS:
        conn.execute(f'ALTER TABLE playlist_items ADD COLUMN {column}')
    for column in PLAYLIST_COLUMNS:
        conn.execute(f'ALTER TABLE playlists ADD COLUMN {column}')
    # The provider content hash is an unordered sync digest; it cannot guard
    # ordered local edits. Keep that digest and establish an independent token.
    conn.execute("UPDATE playlists SET local_revision=lower(hex(randomblob(16))) WHERE is_current=1")
    # Account lists (Liked Music and Saved Episodes) retain source membership.
    # Historical memberships are immutable; only current mirrored playlists
    # acquire recording references during this upgrade.
    conn.execute('''
        UPDATE playlist_items SET recording_id=source.recording_id
        FROM track_sources source
        JOIN playlists p ON p.is_current=1
        JOIN playlist_scopes scope ON scope.id=p.playlist_scope_id
        WHERE playlist_items.track_source_id=source.id
          AND playlist_items.playlist_id=p.id
          AND playlist_items.recording_id IS NULL
          AND scope.kind IN ('app','shared')
    ''')
    # Existing provider playlists already have a local ordered snapshot. Record it
    # as the initial comparison point, keeping occurrence IDs and the remote ID.
    for playlist in conn.execute('''
        SELECT p.id,p.title,p.local_revision FROM playlists p
        JOIN playlist_scopes s ON s.id=p.playlist_scope_id
        WHERE p.is_current=1 AND s.kind='shared' AND p.account_id IS NOT NULL
          AND s.provider_playlist_id NOT IN ('LM','SE')
    ''').fetchall():
        entries = conn.execute('''
            SELECT i.id,s.video_id FROM playlist_items i
            JOIN track_sources s ON s.id=i.track_source_id
            WHERE i.playlist_id=? ORDER BY i.position
        ''', (playlist[0],)).fetchall()
        if any(not entry[1] for entry in entries):
            continue
        baseline = {'title': playlist[1], 'items': [
            {'local_id': entry[0], 'video_id': entry[1], 'handle': None} for entry in entries],
            'local_revision': playlist[2], 'confirmed_at': None}
        conn.execute('UPDATE playlists SET mirror_baseline=? WHERE id=?',
                     (json.dumps(baseline), playlist[0]))


def validate(conn):
    scope_sql, = conn.execute("SELECT sql FROM sqlite_schema WHERE name='playlist_scopes'").fetchone()
    if SCOPE_CHECK not in scope_sql or OLD_SCOPE_CHECK in scope_sql:
        raise MigrationError('App playlist mirrors are unavailable')
    if not conn.execute("SELECT 1 FROM schema_changes WHERE name='remove_domain_integrity_guards'").fetchone():
        for name in ('playlists_scope_insert', 'playlists_scope_update'):
            sql, = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
            if APP_GUARD not in sql:
                raise MigrationError('App playlist ownership guard is stale')
        sql, = conn.execute("SELECT sql FROM sqlite_schema WHERE name='immutable_playlist_scope_identity'").fetchone()
        if SCOPE_IDENTITY_GUARD not in sql:
            raise MigrationError('App playlist mirror identity guard is stale')
        sql, = conn.execute("SELECT sql FROM sqlite_schema WHERE name='playlists_membership_update'").fetchone()
        if MEMBERSHIP_GUARD not in sql:
            raise MigrationError('App playlist account adoption is unavailable')
        for name in ('playlist_items_active_owner_insert', 'playlist_items_active_owner_update'):
            sql, = conn.execute('SELECT sql FROM sqlite_schema WHERE name=?', (name,)).fetchone()
            if OWNER_GUARD not in sql:
                raise MigrationError('Mirrored playlist occurrences lack an owner')
    cutover = conn.execute("SELECT 1 FROM schema_changes WHERE name='playback_state_cutover'").fetchone() is not None
    retired_source_choices = conn.execute(
        "SELECT 1 FROM schema_changes WHERE name='retire_playlist_item_source_choices'"
    ).fetchone() is not None
    playlist_columns = (
        ('mirror_baseline_revision', 'mirror_attempt_active', 'local_revision')
        if cutover else tuple(column.split()[0] for column in PLAYLIST_COLUMNS)
    )
    checks = [('playlists', set(playlist_columns))]
    if not retired_source_choices:
        checks.insert(0, ('playlist_items', {column.split()[0] for column in ITEM_COLUMNS}))
    for table, expected in checks:
        installed = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
        if expected - installed:
            raise MigrationError(f'Playlist mirror storage is missing: {table}')
