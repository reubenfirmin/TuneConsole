"""Replace SQLite JSON On Air launch tokens, seed references, mirror state and TV continuations."""
import json

from yt_playlist.core import destination_schema
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.playlist_mirrors import write_mirror_attempt, write_mirror_baseline
from yt_playlist.repos.state_document_files import PLAYBACK, TV
from .drop_dead_schema_columns import _rewrite_table_sql

NAME = 'playback_state_cutover'
SEED_TRIGGERS = (
    'radio_seed_retains_entry_delete',
    'radio_seed_retains_entry_rekey',
    'radio_seed_retains_run_delete',
    'radio_seed_retains_run_rekey',
)
RETIRED_SETTINGS = (
    'radio_seed_reference',
    'choice_playback_pending',
    'tv_unresolved_continuations',
)
LAUNCH_INDEX_NAME = 'uq_radio_sessions_launch_id'
LAUNCH_INDEX = f'CREATE UNIQUE INDEX {LAUNCH_INDEX_NAME} ON radio_sessions(launch_id) WHERE launch_id IS NOT NULL'
ACTIVE_PLAYLISTS_VIEW = (
    'CREATE VIEW active_playlists AS '
    'SELECT p.*,s.provider_playlist_id FROM playlists p '
    'LEFT JOIN playlist_scopes s ON s.id=p.playlist_scope_id WHERE p.is_current=1'
)
OLD_RADIO_SESSIONS_SQL = (
    "CREATE TABLE radio_sessions (\n"
    " id TEXT PRIMARY KEY NOT NULL CHECK(length(id)>0),\n"
    " account_id INTEGER REFERENCES accounts(id),\n"
    " playlist_scope_id TEXT REFERENCES playlist_scopes(id),\n"
    " status TEXT NOT NULL CHECK(status IN ('reserved','preparing','awaiting_playback','playing','appending','replacing','conflict','stopping','stopped')),\n"
    " revision INTEGER CHECK(revision IS NULL OR typeof(revision)='integer' AND revision>=1),\n"
    " recovery_filename TEXT,\n"
    " recovery_digest TEXT CHECK(length(recovery_digest)=64),\n"
    " recovery_bytes INTEGER CHECK(recovery_bytes IS NULL OR typeof(recovery_bytes)='integer' AND recovery_bytes BETWEEN 1 AND 16777216),\n"
    " updated_at REAL CHECK(updated_at IS NULL OR typeof(updated_at) IN ('integer','real') AND abs(updated_at)<=1.7976931348623157e308)\n"
    ", selected INTEGER NOT NULL DEFAULT 0 CHECK(selected IN (0,1)), launch_ids TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(launch_ids) AND json_type(launch_ids)='array'),\n"
    " first_sounds_active INTEGER NOT NULL DEFAULT 0 CHECK(first_sounds_active IN (0,1) AND (first_sounds_active=0 OR (status='reserved' AND launch_ids='[]'))),\n"
    " CHECK (\n"
    "   (status='reserved' AND revision IS NULL AND recovery_filename IS NULL AND recovery_digest IS NULL\n"
    "    AND recovery_bytes IS NULL AND playlist_scope_id IS NULL AND selected=0\n"
    "    AND updated_at IS NULL)\n"
    "   OR (status<>'reserved' AND revision IS NOT NULL\n"
    "       AND recovery_filename IS NOT NULL AND recovery_digest IS NOT NULL\n"
    "       AND recovery_bytes IS NULL IS 0 AND recovery_bytes IS NOT NULL AND updated_at IS NOT NULL)\n"
    " )\n)"
).replace('recovery_bytes IS NULL IS 0 AND ', '')
OLD_PLAYLISTS_SQL = (
    'CREATE TABLE "playlists" (\n'
    '  id INTEGER PRIMARY KEY AUTOINCREMENT,\n'
    '  account_id INTEGER REFERENCES accounts(id),\n'
    '  title TEXT, track_count INTEGER,\n'
    '  content_hash TEXT,\n'
    '  first_seen REAL, last_seen REAL, last_changed REAL,\n'
    '  created_at REAL,                        -- actual creation time; NULL when unknown, never a sync date\n'
    '  created_at_source TEXT,                 -- local creation or authoritative youtube metadata\n'
    '  thumbnail TEXT, playlist_scope_id TEXT REFERENCES playlist_scopes(id),\n'
    "  is_current INTEGER NOT NULL DEFAULT 1 CHECK(is_current IN (0,1)), tv_continuations TEXT CHECK(tv_continuations IS NULL OR json_type(tv_continuations) IS 'array'), device_generated INTEGER NOT NULL DEFAULT 0 CHECK(device_generated IN (0,1)), mirror_baseline TEXT CHECK(mirror_baseline IS NULL OR json_type(mirror_baseline)='object'), mirror_attempt TEXT CHECK(mirror_attempt IS NULL OR json_type(mirror_attempt)='object'), local_revision TEXT,\n"
    '  CHECK(account_id IS NULL OR playlist_scope_id IS NOT NULL)\n'
    ",CONSTRAINT ck_playlists_track_count CHECK(track_count IS NULL OR (typeof(track_count)='integer' AND track_count>=0)))"
)


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith(('CREATE TABLE radio_sessions (', 'CREATE TABLE "radio_sessions" (')):
            sql = OLD_RADIO_SESSIONS_SQL
        elif sql.startswith(('CREATE TABLE playlists (', 'CREATE TABLE "playlists" (')):
            sql = OLD_PLAYLISTS_SQL
        elif sql.startswith(f'CREATE UNIQUE INDEX {LAUNCH_INDEX_NAME}'):
            continue
        result.append(sql)
    triggers = {
        sql.split()[2]: sql
        for sql in destination_schema.release_definition()['statements']
        if sql.startswith('CREATE TRIGGER ')
    }
    return (*result, *(triggers[name] for name in SEED_TRIGGERS))


def _decode_json(raw, expected_type, message):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise MigrationError(message) from exc
    if not isinstance(value, expected_type):
        raise MigrationError(message)
    return value


def install(conn, _context):
    present_triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(SEED_TRIGGERS) <= present_triggers:
        raise MigrationError('Incomplete Radio seed retention trigger inventory')

    # 1. radio_sessions.launch_ids -> launch_id
    launches = []
    seen_tokens = set()
    for session_id, raw, first_sounds_active in conn.execute(
        "SELECT id,launch_ids,first_sounds_active FROM radio_sessions WHERE launch_ids<>'[]'"
    ).fetchall():
        tokens = _decode_json(raw, list, 'Invalid stored Radio launch tokens')
        if (len(tokens) != 1 or not isinstance(tokens[0], str) or not tokens[0]
                or first_sounds_active or tokens[0] in seen_tokens):
            raise MigrationError('Invalid stored Radio launch tokens')
        seen_tokens.add(tokens[0])
        launches.append((tokens[0], session_id))

    conn.execute('ALTER TABLE radio_sessions ADD COLUMN launch_id TEXT CHECK(launch_id IS NULL OR length(launch_id)>0)')
    if launches:
        conn.executemany('UPDATE radio_sessions SET launch_id=? WHERE id=?', launches)
    _rewrite_table_sql(conn, 'radio_sessions', ((" AND launch_ids='[]'", ' AND launch_id IS NULL'),))
    conn.execute('ALTER TABLE radio_sessions DROP COLUMN launch_ids')
    conn.execute(LAUNCH_INDEX)

    # 2. settings radio_seed_reference & choice_playback_pending -> PLAYBACK; drop 4 seed triggers
    seed_row = conn.execute("SELECT value FROM settings WHERE key='radio_seed_reference'").fetchone()
    if seed_row is not None and seed_row[0] is not None:
        seed_doc = _decode_json(seed_row[0], dict, 'Invalid stored Radio seed reference')
        PLAYBACK.write(conn, 'radio-seed-reference', seed_doc)
        if PLAYBACK.read(conn, 'radio-seed-reference') != seed_doc:
            raise MigrationError('Radio seed reference conversion was incomplete')
    conn.execute("DELETE FROM settings WHERE key='radio_seed_reference'")

    binding_row = conn.execute("SELECT value FROM settings WHERE key='choice_playback_pending'").fetchone()
    if binding_row is not None and binding_row[0] is not None:
        pending_bindings = _decode_json(binding_row[0], list, 'Invalid stored playback binding handoff')
        if any(not isinstance(item, dict) for item in pending_bindings):
            raise MigrationError('Invalid stored playback binding handoff')
        if pending_bindings:
            PLAYBACK.write(conn, 'choice-playback-pending', pending_bindings)
            if PLAYBACK.read(conn, 'choice-playback-pending') != pending_bindings:
                raise MigrationError('Playback binding handoff conversion was incomplete')
    conn.execute("DELETE FROM settings WHERE key='choice_playback_pending'")

    for name in SEED_TRIGGERS:
        conn.execute(f'DROP TRIGGER "{name}"')

    # 3. playlists.mirror_baseline & mirror_attempt -> PLAYBACK + scalar headers
    conn.execute('ALTER TABLE playlists ADD COLUMN mirror_baseline_revision TEXT')
    conn.execute(
        'ALTER TABLE playlists ADD COLUMN mirror_attempt_active INTEGER NOT NULL DEFAULT 0 '
        'CHECK(mirror_attempt_active IN (0,1))'
    )
    for playlist_id, raw in conn.execute(
        'SELECT id,mirror_baseline FROM playlists WHERE mirror_baseline IS NOT NULL'
    ).fetchall():
        baseline = _decode_json(raw, dict, 'Invalid stored playlist mirror baseline')
        rev = write_mirror_baseline(conn, playlist_id, baseline)
        if PLAYBACK.read(conn, f'mirror-baseline:{playlist_id}') != baseline:
            raise MigrationError('Playlist mirror baseline conversion was incomplete')
        conn.execute('UPDATE playlists SET mirror_baseline_revision=? WHERE id=?', (rev, playlist_id))

    for playlist_id, raw in conn.execute(
        'SELECT id,mirror_attempt FROM playlists WHERE mirror_attempt IS NOT NULL'
    ).fetchall():
        attempt = _decode_json(raw, dict, 'Invalid stored playlist mirror attempt')
        write_mirror_attempt(conn, playlist_id, attempt)
        if PLAYBACK.read(conn, f'mirror-attempt:{playlist_id}') != attempt:
            raise MigrationError('Playlist mirror attempt conversion was incomplete')
        conn.execute('UPDATE playlists SET mirror_attempt_active=1 WHERE id=?', (playlist_id,))

    # 4. playlists.tv_continuations + settings tv_unresolved_continuations -> TV ('continuations')
    continuations = []
    for playlist_id, raw in conn.execute(
        'SELECT id,tv_continuations FROM playlists WHERE tv_continuations IS NOT NULL'
    ).fetchall():
        rows = _decode_json(raw, list, 'Invalid stored TV continuations')
        if any(not isinstance(item, dict) or type(item.get('id')) is not int for item in rows):
            raise MigrationError('Invalid stored TV continuations')
        continuations.extend({**item, 'membership': playlist_id} for item in rows)

    unresolved_row = conn.execute("SELECT value FROM settings WHERE key='tv_unresolved_continuations'").fetchone()
    if unresolved_row is not None and unresolved_row[0] is not None:
        rows = _decode_json(unresolved_row[0], list, 'Invalid stored TV continuations')
        if any(not isinstance(item, dict) or type(item.get('id')) is not int for item in rows):
            raise MigrationError('Invalid stored TV continuations')
        continuations.extend({**item, 'membership': None} for item in rows)
    conn.execute("DELETE FROM settings WHERE key='tv_unresolved_continuations'")

    if continuations:
        continuations.sort(key=lambda item: int(item['id']))
        TV.write(conn, 'continuations', continuations)
        if TV.read(conn, 'continuations') != continuations:
            raise MigrationError('TV continuations conversion was incomplete')

    # 5. Drop retired JSON columns on playlists and recreate active_playlists view
    conn.execute('DROP VIEW active_playlists')
    conn.execute('ALTER TABLE playlists DROP COLUMN tv_continuations')
    conn.execute('ALTER TABLE playlists DROP COLUMN mirror_baseline')
    conn.execute('ALTER TABLE playlists DROP COLUMN mirror_attempt')
    conn.execute(ACTIVE_PLAYLISTS_VIEW)


def validate(conn):
    radio_cols = {row[1] for row in conn.execute('PRAGMA table_info(radio_sessions)')}
    if 'launch_ids' in radio_cols or 'launch_id' not in radio_cols:
        raise MigrationError('Radio session launch tokens have not been converted')
    playlist_cols = {row[1] for row in conn.execute('PRAGMA table_info(playlists)')}
    if ({'tv_continuations', 'mirror_baseline', 'mirror_attempt'} & playlist_cols
            or not {'mirror_baseline_revision', 'mirror_attempt_active'} <= playlist_cols):
        raise MigrationError('Playlist mirror and TV continuation columns have not been converted')
    if set(SEED_TRIGGERS) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Radio seed retention triggers remain installed')
    if conn.execute(
        "SELECT 1 FROM settings WHERE key IN ('radio_seed_reference','choice_playback_pending','tv_unresolved_continuations') LIMIT 1"
    ).fetchone():
        raise MigrationError('Playback JSON state remains in settings')
