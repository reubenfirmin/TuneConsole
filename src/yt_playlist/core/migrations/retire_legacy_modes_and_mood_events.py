"""Retire legacy taste-mode storage and move mood events onto player_events (#1930)."""
import re

from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions

NAME = 'retire_legacy_modes_and_mood_events'

_OBJECT = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|VIEW|TRIGGER|INDEX) ["`]?([^\s("`]+)')

_OLD_PLAYER_ACCOUNT = (
    "account_id INTEGER REFERENCES accounts(id) "
    "CHECK(account_id IS NOT NULL OR kind='taste_steering')"
)
_NEW_PLAYER_ACCOUNT = (
    "account_id INTEGER REFERENCES accounts(id) "
    "CHECK(account_id IS NOT NULL OR kind IN ('taste_steering','recommendation_sound'))"
)

OLD_MOOD_EVENTS_TABLE = (
    "CREATE TABLE mood_events (id INTEGER PRIMARY KEY AUTOINCREMENT,created_at REAL NOT NULL,"
    "direction INTEGER NOT NULL, seeds TEXT NOT NULL DEFAULT '[]' CHECK(json_type(seeds) IS 'array'))"
)
OLD_IX_MOOD_EVENT_ORDER = 'CREATE INDEX ix_mood_event_order ON mood_events(created_at,id)'

OLD_MOOD_RETAINS_DELETE = (
    "CREATE TRIGGER mood_taste_retains_recordings_delete BEFORE DELETE ON recordings\n"
    "                WHEN (EXISTS(SELECT 1 FROM mood_events o,json_each(o.seeds) f WHERE f.value->>'recording_id'=OLD.id) "
    "OR EXISTS(SELECT 1 FROM settings s,json_each(s.value,'$.entries') f WHERE s.key='taste_saved_comparison' AND f.value->>'recording_id'=OLD.id))\n"
    "                BEGIN SELECT RAISE(ABORT,'A saved mood or taste snapshot retains this identity'); END"
)
NEW_MOOD_RETAINS_DELETE = (
    "CREATE TRIGGER mood_taste_retains_recordings_delete BEFORE DELETE ON recordings\n"
    "                WHEN (EXISTS(SELECT 1 FROM player_events o,json_each(o.payload) f WHERE o.kind='recommendation_sound' AND f.value->>'recording_id'=OLD.id) "
    "OR EXISTS(SELECT 1 FROM settings s,json_each(s.value,'$.entries') f WHERE s.key='taste_saved_comparison' AND f.value->>'recording_id'=OLD.id))\n"
    "                BEGIN SELECT RAISE(ABORT,'A saved mood or taste snapshot retains this identity'); END"
)

OLD_MOOD_RETAINS_REKEY = (
    "CREATE TRIGGER mood_taste_retains_recordings_rekey BEFORE UPDATE OF id ON recordings\n"
    "                WHEN NEW.id IS NOT OLD.id AND (EXISTS(SELECT 1 FROM mood_events o,json_each(o.seeds) f WHERE f.value->>'recording_id'=OLD.id) "
    "OR EXISTS(SELECT 1 FROM settings s,json_each(s.value,'$.entries') f WHERE s.key='taste_saved_comparison' AND f.value->>'recording_id'=OLD.id))\n"
    "                BEGIN SELECT RAISE(ABORT,'A saved mood or taste snapshot retains this identity'); END"
)
NEW_MOOD_RETAINS_REKEY = (
    "CREATE TRIGGER mood_taste_retains_recordings_rekey BEFORE UPDATE OF id ON recordings\n"
    "                WHEN NEW.id IS NOT OLD.id AND (EXISTS(SELECT 1 FROM player_events o,json_each(o.payload) f WHERE o.kind='recommendation_sound' AND f.value->>'recording_id'=OLD.id) "
    "OR EXISTS(SELECT 1 FROM settings s,json_each(s.value,'$.entries') f WHERE s.key='taste_saved_comparison' AND f.value->>'recording_id'=OLD.id))\n"
    "                BEGIN SELECT RAISE(ABORT,'A saved mood or taste snapshot retains this identity'); END"
)

_PLAYLISTS_IS_CURRENT = 'is_current INTEGER NOT NULL DEFAULT 1 CHECK(is_current IN (0,1)),'
_PLAYLISTS_MODE_COLUMNS = (
    ' picked_mode_id INTEGER REFERENCES taste_groups(legacy_mode_id),'
    ' picked_ranker TEXT,'
    ' mode_picked_at REAL CHECK(\n'
    '        (mode_picked_at IS NULL AND picked_mode_id IS NULL AND picked_ranker IS NULL)\n'
    '        OR (mode_picked_at IS NOT NULL AND picked_mode_id IS NOT NULL)),'
)
_PLAYLISTS_MODE_COLUMNS_STRIPPED = ' picked_mode_id INTEGER, picked_ranker TEXT, mode_picked_at REAL,'

OLD_TASTE_GROUPS_TABLE = (
    "CREATE TABLE taste_groups ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
    "external_key TEXT NOT NULL UNIQUE CHECK(length(external_key)>0),"
    "legacy_mode_id INTEGER UNIQUE,"
    "created_at REAL NOT NULL CHECK(typeof(created_at) IN ('real','integer') AND abs(created_at)<=1.7976931348623157e308), "
    "mode_label TEXT, mode_families TEXT, mode_centroid BLOB, "
    "mode_size INTEGER CHECK(mode_size IS NULL OR (typeof(mode_size)='integer' AND mode_size>=0)), "
    "mode_rep_keys TEXT, "
    "mode_first_seen REAL CHECK(mode_first_seen IS NULL OR (typeof(mode_first_seen) IN ('integer','real') AND abs(mode_first_seen)<=1.7976931348623157e308)), "
    "mode_last_seen REAL CHECK(mode_last_seen IS NULL OR (typeof(mode_last_seen) IN ('integer','real') AND abs(mode_last_seen)<=1.7976931348623157e308)), "
    "mode_space TEXT, "
    "mode_active INTEGER CHECK(mode_active IS NULL OR (typeof(mode_active)='integer' AND mode_active IN (0,1))), "
    "mode_payload_retired_at REAL CHECK("
    "(mode_payload_retired_at IS NULL AND mode_label IS NULL AND mode_families IS NULL AND mode_centroid IS NULL "
    "AND mode_size IS NULL AND mode_rep_keys IS NULL AND mode_first_seen IS NULL AND mode_last_seen IS NULL "
    "AND mode_space IS NULL AND mode_active IS NULL) OR "
    "(legacy_mode_id IS NOT NULL AND mode_label IS NOT NULL AND mode_families IS NOT NULL AND mode_centroid IS NOT NULL "
    "AND mode_size IS NOT NULL AND mode_rep_keys IS NOT NULL AND mode_first_seen IS NOT NULL AND mode_last_seen IS NOT NULL "
    "AND mode_space IS NOT NULL AND mode_active IS NOT NULL)), "
    "current_definition TEXT CHECK(current_definition IS NULL OR json_type(current_definition)='object'))"
)

NEW_TASTE_GROUPS_TABLE = (
    "CREATE TABLE taste_groups ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
    "external_key TEXT NOT NULL UNIQUE CHECK(length(external_key)>0),"
    "created_at REAL NOT NULL CHECK(typeof(created_at) IN ('real','integer') AND abs(created_at)<=1.7976931348623157e308), "
    "current_definition TEXT CHECK(current_definition IS NULL OR json_type(current_definition)='object'))"
)

OLD_LEGACY_MODE_PAYLOADS_VIEW = (
    'CREATE VIEW legacy_mode_payloads AS SELECT legacy_mode_id AS mode_id,mode_label AS label,'
    'mode_families AS families,mode_centroid AS centroid,mode_size AS size,mode_rep_keys AS rep_keys,'
    'mode_first_seen AS first_seen,mode_last_seen AS last_seen,mode_space AS space,mode_active AS active,'
    'mode_payload_retired_at AS payload_retired_at FROM taste_groups WHERE mode_label IS NOT NULL'
)
OLD_TASTE_MODE_OFFERS_VIEW = (
    "CREATE VIEW taste_mode_offers AS\n"
    "        SELECT CAST(substr(s.key,19) AS INTEGER) AS epoch,\n"
    "            offer.key AS lane, offer.value->>0 AS mode_id, offer.value->>2 AS ranker,\n"
    "            offer.value->>3 AS created_at, offer.value->>1 AS legacy_mode_id\n"
    "        FROM settings s CROSS JOIN json_each(s.value) offer WHERE s.key GLOB 'taste_mode_offers:*'"
)
OLD_IX_MODE_PICK_MODE_TIME = (
    'CREATE INDEX ix_mode_pick_mode_time ON playlists(picked_mode_id,mode_picked_at) '
    'WHERE picked_mode_id IS NOT NULL'
)

OLD_MODE_TRIGGERS = (
    "CREATE TRIGGER allocated_taste_mode_delete BEFORE DELETE ON taste_groups\n"
    "            BEGIN UPDATE settings SET value=max(CAST(value AS INTEGER),coalesce(OLD.legacy_mode_id,0))\n"
    "            WHERE key='taste_mode_high_water'\n"
    "            AND max(CAST(value AS INTEGER),coalesce(OLD.legacy_mode_id,0))>CAST(value AS INTEGER); END",
    "CREATE TRIGGER allocated_taste_mode_insert BEFORE INSERT ON taste_groups\n"
    "            BEGIN UPDATE settings SET value=max(CAST(value AS INTEGER),coalesce(NEW.legacy_mode_id,0))\n"
    "            WHERE key='taste_mode_high_water'\n"
    "            AND max(CAST(value AS INTEGER),coalesce(NEW.legacy_mode_id,0))>CAST(value AS INTEGER); END",
    "CREATE TRIGGER allocated_taste_mode_update BEFORE UPDATE OF legacy_mode_id ON taste_groups\n"
    "            BEGIN UPDATE settings SET value=max(CAST(value AS INTEGER),coalesce(OLD.legacy_mode_id,0),coalesce(NEW.legacy_mode_id,0))\n"
    "            WHERE key='taste_mode_high_water'\n"
    "            AND max(CAST(value AS INTEGER),coalesce(OLD.legacy_mode_id,0),coalesce(NEW.legacy_mode_id,0))>CAST(value AS INTEGER); END",
    "CREATE TRIGGER complete_taste_mode_reactivation BEFORE UPDATE ON taste_groups\n"
    "        WHEN NEW.mode_active=1 AND length(NEW.mode_centroid)=0 AND OLD.mode_payload_retired_at IS NOT NULL\n"
    "        BEGIN SELECT RAISE(ABORT,'Retired mode reactivation requires a new payload'); END",
    "CREATE TRIGGER monotonic_taste_mode_allocation BEFORE UPDATE OF value ON settings\n"
    "        WHEN OLD.key='taste_mode_high_water' AND CAST(NEW.value AS INTEGER)<CAST(OLD.value AS INTEGER)\n"
    "        BEGIN SELECT RAISE(ABORT,'Mode allocation cannot go backwards'); END",
    "CREATE TRIGGER playlist_legacy_mode_pick_insert BEFORE INSERT ON playlists\n"
    "            WHEN NEW.picked_mode_id IS NOT NULL AND NOT EXISTS(\n"
    "                SELECT 1 FROM taste_groups WHERE legacy_mode_id=NEW.picked_mode_id AND mode_label IS NOT NULL)\n"
    "            BEGIN SELECT RAISE(ABORT,'FOREIGN KEY constraint failed'); END",
    "CREATE TRIGGER playlist_legacy_mode_pick_update BEFORE UPDATE OF picked_mode_id ON playlists\n"
    "            WHEN NEW.picked_mode_id IS NOT NULL AND NOT EXISTS(\n"
    "                SELECT 1 FROM taste_groups WHERE legacy_mode_id=NEW.picked_mode_id AND mode_label IS NOT NULL)\n"
    "            BEGIN SELECT RAISE(ABORT,'FOREIGN KEY constraint failed'); END",
    "CREATE TRIGGER published_taste_mode_reactivation AFTER UPDATE ON taste_groups\n"
    "        WHEN NEW.mode_active=1 AND NEW.mode_payload_retired_at IS NOT NULL\n"
    "        BEGIN UPDATE taste_groups SET mode_payload_retired_at=NULL WHERE id=NEW.id; END",
)

DROPPED_TABLES = ('mood_events',)
DROPPED_VIEWS = ('legacy_mode_payloads', 'taste_mode_offers')
DROPPED_INDEXES = ('ix_mood_event_order', 'ix_mode_pick_mode_time')
DROPPED_TRIGGERS = (
    'allocated_taste_mode_delete',
    'allocated_taste_mode_insert',
    'allocated_taste_mode_update',
    'monotonic_taste_mode_allocation',
    'complete_taste_mode_reactivation',
    'published_taste_mode_reactivation',
    'playlist_legacy_mode_pick_insert',
    'playlist_legacy_mode_pick_update',
)
DROPPED_PLAYLIST_COLUMNS = ('picked_mode_id', 'picked_ranker', 'mode_picked_at')
RETIRED_GROUP_COLUMNS = (
    'legacy_mode_id', 'mode_label', 'mode_families', 'mode_centroid', 'mode_size',
    'mode_rep_keys', 'mode_first_seen', 'mode_last_seen', 'mode_space', 'mode_active',
    'mode_payload_retired_at',
)
RETIRED_SETTINGS = (
    'taste_mode_maintenance',
    'taste_mode_high_water',
    'rec_autotune_reference',
    'rec_param:modes_k',
    'rec_param:modes_min_members',
    'rec_param:modes_match_threshold',
    'choice_learned:choice_bandit',
)


def predecessor(statements):
    """Restore pre-C299 mood_events and legacy taste-mode DDL when validating older databases."""
    result = []
    for sql in statements:
        name = _OBJECT.match(sql).group(1)
        if name == 'player_events' and _NEW_PLAYER_ACCOUNT in sql:
            sql = sql.replace(_NEW_PLAYER_ACCOUNT, _OLD_PLAYER_ACCOUNT, 1)
        elif name == 'mood_taste_retains_recordings_delete':
            sql = OLD_MOOD_RETAINS_DELETE
        elif name == 'mood_taste_retains_recordings_rekey':
            sql = OLD_MOOD_RETAINS_REKEY
        elif name == 'playlists' and 'picked_mode_id' not in sql:
            sql = sql.replace(_PLAYLISTS_IS_CURRENT, _PLAYLISTS_IS_CURRENT + _PLAYLISTS_MODE_COLUMNS, 1)
        elif name == 'taste_groups' and 'legacy_mode_id' not in sql:
            sql = OLD_TASTE_GROUPS_TABLE
        result.append(sql)
    result.extend((
        OLD_MOOD_EVENTS_TABLE,
        OLD_LEGACY_MODE_PAYLOADS_VIEW,
        OLD_TASTE_MODE_OFFERS_VIEW,
        OLD_IX_MODE_PICK_MODE_TIME,
        OLD_IX_MOOD_EVENT_ORDER,
        *OLD_MODE_TRIGGERS,
    ))
    return tuple(result)


def _rewrite_table_sql(conn, table, transform):
    row = conn.execute(
        "SELECT sql FROM main.sqlite_schema WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if row is None:
        raise MigrationError(f'Missing table for schema rewrite: {table}')
    updated = transform(row[0])
    if updated == row[0]:
        raise MigrationError(f'Unexpected DDL for table rewrite: {table}')
    version = conn.execute('PRAGMA main.schema_version').fetchone()[0]
    conn.execute('PRAGMA writable_schema=ON')
    try:
        conn.execute(
            "UPDATE main.sqlite_schema SET sql=? WHERE type='table' AND name=?",
            (updated, table),
        )
        conn.execute(f'PRAGMA main.schema_version={version + 1}')
    finally:
        conn.execute('PRAGMA writable_schema=RESET')


def install(conn, _context):
    # 1. Relax player_events account constraint for recommendation_sound events and migrate mood_events.
    _rewrite_table_sql(conn, 'player_events',
                       lambda sql: sql.replace(_OLD_PLAYER_ACCOUNT, _NEW_PLAYER_ACCOUNT, 1))
    if 'mood_events' in definitions(conn, ('mood_events',)):
        conn.execute(
            "INSERT INTO player_events(kind, at, feedback_direction, payload) "
            "SELECT 'recommendation_sound', created_at, direction, seeds "
            "FROM mood_events ORDER BY id"
        )
        conn.execute('DROP INDEX IF EXISTS ix_mood_event_order')
        conn.execute('DROP TABLE mood_events')
    conn.execute('DROP TRIGGER IF EXISTS mood_taste_retains_recordings_delete')
    conn.execute('DROP TRIGGER IF EXISTS mood_taste_retains_recordings_rekey')
    conn.execute(NEW_MOOD_RETAINS_DELETE)
    conn.execute(NEW_MOOD_RETAINS_REKEY)

    # 2. Drop legacy taste-mode views, indexes, and triggers.
    for view in DROPPED_VIEWS:
        conn.execute(f'DROP VIEW IF EXISTS {view}')
    for index in DROPPED_INDEXES:
        conn.execute(f'DROP INDEX IF EXISTS {index}')
    for trigger in DROPPED_TRIGGERS:
        conn.execute(f'DROP TRIGGER IF EXISTS {trigger}')

    # 3. Drop legacy mode-pick columns from playlists.
    playlist_cols = {row[1] for row in conn.execute('PRAGMA table_info(playlists)')}
    if any(col in playlist_cols for col in DROPPED_PLAYLIST_COLUMNS):
        _rewrite_table_sql(conn, 'playlists',
                           lambda sql: sql.replace(_PLAYLISTS_MODE_COLUMNS, _PLAYLISTS_MODE_COLUMNS_STRIPPED, 1))
        for col in DROPPED_PLAYLIST_COLUMNS:
            if col in playlist_cols:
                conn.execute(f'ALTER TABLE playlists DROP COLUMN {col}')

    # 4. Rebuild taste_groups without legacy mode columns.
    group_cols = {row[1] for row in conn.execute('PRAGMA table_info(taste_groups)')}
    if any(col in group_cols for col in RETIRED_GROUP_COLUMNS):
        conn.execute(NEW_TASTE_GROUPS_TABLE.replace('CREATE TABLE taste_groups', 'CREATE TABLE taste_groups__new', 1))
        conn.execute(
            "INSERT INTO taste_groups__new(id, external_key, created_at, current_definition) "
            "SELECT id, external_key, created_at, current_definition FROM taste_groups "
            "WHERE current_definition IS NOT NULL "
            "   OR id IN (SELECT group_id FROM group_members WHERE group_id IS NOT NULL) "
            "   OR external_key NOT GLOB 'legacy:*'"
        )
        conn.execute('DROP TABLE taste_groups')
        conn.execute('ALTER TABLE taste_groups__new RENAME TO taste_groups')

    # 5. Clean retired settings keys.
    placeholders = ','.join('?' for _ in RETIRED_SETTINGS)
    conn.execute(
        f"DELETE FROM settings WHERE key IN ({placeholders}) OR key GLOB 'taste_mode_offers:*'",
        RETIRED_SETTINGS,
    )

    if conn.execute('PRAGMA foreign_key_check').fetchone() is not None:
        raise MigrationError('Foreign-key check failed after retiring legacy modes and mood_events')


def validate(conn):
    installed = definitions(conn, (
        'player_events',
        'mood_taste_retains_recordings_delete',
        'mood_taste_retains_recordings_rekey',
        *DROPPED_TABLES,
        *DROPPED_VIEWS,
        *DROPPED_INDEXES,
        *DROPPED_TRIGGERS,
    ))
    if _NEW_PLAYER_ACCOUNT not in installed.get('player_events', ''):
        raise MigrationError('player_events is missing recommendation_sound account constraint')
    from .taste_control_files import CLAUSE
    if ('payload' in {row[1] for row in conn.execute('PRAGMA table_info(player_events)')}
            and (installed.get('mood_taste_retains_recordings_delete') not in
            (NEW_MOOD_RETAINS_DELETE, NEW_MOOD_RETAINS_DELETE.replace(CLAUSE, ''))
            or installed.get('mood_taste_retains_recordings_rekey') not in
            (NEW_MOOD_RETAINS_REKEY, NEW_MOOD_RETAINS_REKEY.replace(CLAUSE, '')))):
        raise MigrationError('Mood recording-retention triggers do not reference player_events')
    for name in (*DROPPED_TABLES, *DROPPED_VIEWS, *DROPPED_INDEXES, *DROPPED_TRIGGERS):
        if name in installed:
            raise MigrationError(f'Retired legacy mode or mood object remains: {name}')
    playlist_cols = {row[1] for row in conn.execute('PRAGMA table_info(playlists)')}
    for col in DROPPED_PLAYLIST_COLUMNS:
        if col in playlist_cols:
            raise MigrationError(f'Retired column remains on playlists: {col}')
    group_cols = {row[1] for row in conn.execute('PRAGMA table_info(taste_groups)')}
    for col in RETIRED_GROUP_COLUMNS:
        if col in group_cols:
            raise MigrationError(f'Retired column remains on taste_groups: {col}')
    placeholders = ','.join('?' for _ in RETIRED_SETTINGS)
    if conn.execute(
        f"SELECT 1 FROM settings WHERE key IN ({placeholders}) OR key GLOB 'taste_mode_offers:*' LIMIT 1",
        RETIRED_SETTINGS,
    ).fetchone():
        raise MigrationError('Retired taste mode or autotune setting remains')
