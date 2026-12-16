"""Replace SQLite JSON playlist scope revisions, cleanup dismissals/attempts and TV appends."""
import json
import math

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.playlist_cleanup_state import DOCUMENT as CLEANUP_DOCUMENT
from yt_playlist.repos.state_document_files import TV, WORKERS

NAME = 'playlist_scope_state_cutover'
CLEANUP_INDEX_NAME = 'ix_pending_playlist_cleanup'
CLEANUP_INDEX_SQL = "CREATE INDEX ix_pending_playlist_cleanup ON playlist_scopes(id) WHERE cleanup_attempts<>'{}'"
OLD_PLAYLIST_SCOPES_SQL = (
    "CREATE TABLE playlist_scopes (id TEXT PRIMARY KEY NOT NULL,provider_playlist_id TEXT,"
    "account_id INTEGER REFERENCES accounts(id),"
    "kind TEXT NOT NULL CHECK(kind IN ('shared','account','legacy','app')),group_name TEXT,"
    "hidden INTEGER NOT NULL DEFAULT 0 CHECK(typeof(hidden)='integer' AND hidden IN (0,1)),"
    "overlap_ignored INTEGER NOT NULL DEFAULT 0 CHECK(typeof(overlap_ignored)='integer' AND overlap_ignored IN (0,1)),"
    "overlap_ignored_at REAL CHECK((overlap_ignored=1 OR overlap_ignored_at IS NULL) AND "
    "(overlap_ignored_at IS NULL OR (typeof(overlap_ignored_at) IN ('integer','real') AND "
    "overlap_ignored_at BETWEEN -1.7976931348623157e308 AND 1.7976931348623157e308))),"
    "origin TEXT CHECK(origin IS NULL OR origin IN ('ordinary','tuneconsole')),"
    "adopted INTEGER CHECK((origin IS NULL AND adopted IS NULL) OR "
    "(origin IS NOT NULL AND typeof(adopted)='integer' AND adopted IN (0,1))),"
    "provenance_description TEXT CHECK(origin IS NOT NULL OR provenance_description IS NULL), "
    "cleanup_dismissals TEXT NOT NULL DEFAULT '{}' CHECK(json_type(cleanup_dismissals)='object'), "
    "library_revisions TEXT NOT NULL DEFAULT '{}' CHECK(json_type(library_revisions)='object'), "
    "recipe_id INTEGER, recipe_revision TEXT CHECK(length(recipe_revision)=32), "
    "recipe_created_at REAL CHECK(recipe_created_at IS NULL OR\n"
    "        (typeof(recipe_created_at) IN ('integer','real') AND abs(recipe_created_at)<=1.7976931348623157e308)), "
    "recipe_recovery_filename TEXT, "
    "recipe_recovery_digest TEXT CHECK(length(recipe_recovery_digest)=64 AND recipe_recovery_digest NOT GLOB '*[^0-9a-f]*'), "
    "recipe_recovery_bytes INTEGER CHECK(\n"
    "        (recipe_revision IS NULL AND recipe_created_at IS NULL AND recipe_recovery_filename IS NULL\n"
    "         AND recipe_recovery_digest IS NULL AND recipe_recovery_bytes IS NULL)\n"
    "        OR (recipe_revision IS NOT NULL AND recipe_id IS NOT NULL AND recipe_recovery_filename IS NOT NULL\n"
    "            AND recipe_recovery_digest IS NOT NULL AND typeof(recipe_recovery_bytes)='integer' AND recipe_recovery_bytes BETWEEN 1 AND 16777216)\n"
    "    ), recipe_media TEXT CHECK(recipe_media IN ('audio','video')), recipe_model TEXT, recipe_journey TEXT, "
    "recipe_opportunity_id TEXT, recipe_option_id TEXT, canvas_id INTEGER, "
    "canvas_revision TEXT CHECK(length(canvas_revision)=32), "
    "canvas_created_at REAL CHECK(canvas_created_at IS NULL OR\n"
    "        (typeof(canvas_created_at) IN ('integer','real') AND abs(canvas_created_at)<=1.7976931348623157e308)), "
    "canvas_recovery_filename TEXT, "
    "canvas_recovery_digest TEXT CHECK(length(canvas_recovery_digest)=64 AND canvas_recovery_digest NOT GLOB '*[^0-9a-f]*'), "
    "canvas_recovery_bytes INTEGER CHECK(\n"
    "        (canvas_revision IS NULL AND canvas_created_at IS NULL AND canvas_recovery_filename IS NULL\n"
    "         AND canvas_recovery_digest IS NULL AND canvas_recovery_bytes IS NULL)\n"
    "        OR (canvas_revision IS NOT NULL AND canvas_id IS NOT NULL AND canvas_recovery_filename IS NOT NULL\n"
    "            AND canvas_recovery_digest IS NOT NULL AND typeof(canvas_recovery_bytes)='integer' AND canvas_recovery_bytes BETWEEN 1 AND 16777216)\n"
    "    ), radio_origin INTEGER NOT NULL DEFAULT 0 CHECK(radio_origin IN (0,1)), "
    "cleanup_attempts TEXT NOT NULL DEFAULT '{}' CHECK(json_type(cleanup_attempts) IS 'object'), "
    "tv_appends TEXT CHECK(tv_appends IS NULL OR json_type(tv_appends) IS 'array'),"
    "CHECK((kind='account' AND account_id IS NOT NULL) OR (kind<>'account' AND account_id IS NULL)),"
    "UNIQUE(provider_playlist_id,account_id),CHECK(kind='app' OR provider_playlist_id IS NOT NULL))"
)
PREDECESSOR_TRIGGERS = {
    'owned_playlist_revisions_insert': (
        "CREATE TRIGGER owned_playlist_revisions_insert BEFORE INSERT ON playlist_scopes\n"
        "            WHEN EXISTS(SELECT 1 FROM json_each(NEW.library_revisions) r\n"
        "                LEFT JOIN accounts a ON a.id=CAST(r.key AS INTEGER)\n"
        "                WHERE r.type<>'integer' OR r.value<0 OR CAST(a.id AS TEXT) IS NOT r.key\n"
        "                   OR (NEW.kind='account' AND NEW.account_id IS NOT a.id))\n"
        "              OR EXISTS(SELECT 1 FROM json_each(NEW.library_revisions) GROUP BY key HAVING count(*)>1)\n"
        "            BEGIN SELECT RAISE(ABORT,'Invalid playlist scope revisions'); END"
    ),
    'owned_playlist_revisions_update': (
        "CREATE TRIGGER owned_playlist_revisions_update BEFORE UPDATE OF library_revisions ON playlist_scopes\n"
        "            WHEN EXISTS(SELECT 1 FROM json_each(NEW.library_revisions) r\n"
        "                LEFT JOIN accounts a ON a.id=CAST(r.key AS INTEGER)\n"
        "                WHERE r.type<>'integer' OR r.value<0 OR CAST(a.id AS TEXT) IS NOT r.key\n"
        "                   OR (NEW.kind='account' AND NEW.account_id IS NOT a.id))\n"
        "              OR EXISTS(SELECT 1 FROM json_each(NEW.library_revisions) GROUP BY key HAVING count(*)>1)\n"
        "            BEGIN SELECT RAISE(ABORT,'Invalid playlist scope revisions'); END"
    ),
    'playlist_revision_action_targets_delete': (
        "CREATE TRIGGER playlist_revision_action_targets_delete AFTER DELETE ON action_targets WHEN OLD.role='placement' BEGIN UPDATE playlist_scopes SET library_revisions=json_patch(library_revisions,(\n"
        "        SELECT json_group_object(a.account_id,COALESCE(json_extract(library_revisions,'$.\"'||a.account_id||'\"'),0)+a.delta)\n"
        "        FROM (SELECT account_id,count(*) AS delta FROM (SELECT OLD.playlist_scope_id AS playlist_scope_id,OLD.account_id AS account_id FROM actions a WHERE a.id=OLD.action_id AND a.kind='add_tracks' AND a.status='pending' AND OLD.playlist_scope_id IS NOT NULL AND OLD.account_id IS NOT NULL)\n"
        "              WHERE playlist_scope_id=playlist_scopes.id GROUP BY account_id) a))\n"
        "        WHERE id IN (SELECT playlist_scope_id FROM (SELECT OLD.playlist_scope_id AS playlist_scope_id,OLD.account_id AS account_id FROM actions a WHERE a.id=OLD.action_id AND a.kind='add_tracks' AND a.status='pending' AND OLD.playlist_scope_id IS NOT NULL AND OLD.account_id IS NOT NULL)); END"
    ),
    'playlist_revision_action_targets_insert': (
        "CREATE TRIGGER playlist_revision_action_targets_insert AFTER INSERT ON action_targets WHEN NEW.role='placement' BEGIN UPDATE playlist_scopes SET library_revisions=json_patch(library_revisions,(\n"
        "        SELECT json_group_object(a.account_id,COALESCE(json_extract(library_revisions,'$.\"'||a.account_id||'\"'),0)+a.delta)\n"
        "        FROM (SELECT account_id,count(*) AS delta FROM (SELECT NEW.playlist_scope_id AS playlist_scope_id,NEW.account_id AS account_id FROM actions a WHERE a.id=NEW.action_id AND a.kind='add_tracks' AND a.status='pending' AND NEW.playlist_scope_id IS NOT NULL AND NEW.account_id IS NOT NULL)\n"
        "              WHERE playlist_scope_id=playlist_scopes.id GROUP BY account_id) a))\n"
        "        WHERE id IN (SELECT playlist_scope_id FROM (SELECT NEW.playlist_scope_id AS playlist_scope_id,NEW.account_id AS account_id FROM actions a WHERE a.id=NEW.action_id AND a.kind='add_tracks' AND a.status='pending' AND NEW.playlist_scope_id IS NOT NULL AND NEW.account_id IS NOT NULL)); END"
    ),
    'playlist_revision_actions_update': (
        "CREATE TRIGGER playlist_revision_actions_update AFTER UPDATE ON actions WHEN NEW.kind='add_tracks' AND (OLD.status='pending' OR NEW.status='pending') BEGIN UPDATE playlist_scopes SET library_revisions=json_patch(library_revisions,(\n"
        "        SELECT json_group_object(a.account_id,COALESCE(json_extract(library_revisions,'$.\"'||a.account_id||'\"'),0)+a.delta)\n"
        "        FROM (SELECT account_id,count(*) AS delta FROM (SELECT playlist_scope_id AS playlist_scope_id,account_id AS account_id FROM action_targets WHERE action_id=NEW.id AND role='placement' AND playlist_scope_id IS NOT NULL AND account_id IS NOT NULL)\n"
        "              WHERE playlist_scope_id=playlist_scopes.id GROUP BY account_id) a))\n"
        "        WHERE id IN (SELECT playlist_scope_id FROM (SELECT playlist_scope_id AS playlist_scope_id,account_id AS account_id FROM action_targets WHERE action_id=NEW.id AND role='placement' AND playlist_scope_id IS NOT NULL AND account_id IS NOT NULL)); END"
    ),
    'playlist_revision_playlist_items_delete': (
        "CREATE TRIGGER playlist_revision_playlist_items_delete AFTER DELETE ON playlist_items BEGIN UPDATE playlist_scopes SET library_revisions=json_patch(library_revisions,(\n"
        "        SELECT json_group_object(a.account_id,COALESCE(json_extract(library_revisions,'$.\"'||a.account_id||'\"'),0)+a.delta)\n"
        "        FROM (SELECT account_id,count(*) AS delta FROM (SELECT playlist_scope_id AS playlist_scope_id,account_id AS account_id FROM playlists WHERE id=OLD.playlist_id AND playlist_scope_id IS NOT NULL AND account_id IS NOT NULL)\n"
        "              WHERE playlist_scope_id=playlist_scopes.id GROUP BY account_id) a))\n"
        "        WHERE id IN (SELECT playlist_scope_id FROM (SELECT playlist_scope_id AS playlist_scope_id,account_id AS account_id FROM playlists WHERE id=OLD.playlist_id AND playlist_scope_id IS NOT NULL AND account_id IS NOT NULL)); END"
    ),
    'playlist_revision_playlist_items_insert': (
        "CREATE TRIGGER playlist_revision_playlist_items_insert AFTER INSERT ON playlist_items BEGIN UPDATE playlist_scopes SET library_revisions=json_patch(library_revisions,(\n"
        "        SELECT json_group_object(a.account_id,COALESCE(json_extract(library_revisions,'$.\"'||a.account_id||'\"'),0)+a.delta)\n"
        "        FROM (SELECT account_id,count(*) AS delta FROM (SELECT playlist_scope_id AS playlist_scope_id,account_id AS account_id FROM playlists WHERE id=NEW.playlist_id AND playlist_scope_id IS NOT NULL AND account_id IS NOT NULL)\n"
        "              WHERE playlist_scope_id=playlist_scopes.id GROUP BY account_id) a))\n"
        "        WHERE id IN (SELECT playlist_scope_id FROM (SELECT playlist_scope_id AS playlist_scope_id,account_id AS account_id FROM playlists WHERE id=NEW.playlist_id AND playlist_scope_id IS NOT NULL AND account_id IS NOT NULL)); END"
    ),
    'playlist_revision_playlist_items_update': (
        "CREATE TRIGGER playlist_revision_playlist_items_update AFTER UPDATE ON playlist_items BEGIN UPDATE playlist_scopes SET library_revisions=json_patch(library_revisions,(\n"
        "        SELECT json_group_object(a.account_id,COALESCE(json_extract(library_revisions,'$.\"'||a.account_id||'\"'),0)+a.delta)\n"
        "        FROM (SELECT account_id,count(*) AS delta FROM (SELECT playlist_scope_id AS playlist_scope_id,account_id AS account_id FROM playlists WHERE id=OLD.playlist_id AND playlist_scope_id IS NOT NULL AND account_id IS NOT NULL)\n"
        "              WHERE playlist_scope_id=playlist_scopes.id GROUP BY account_id) a))\n"
        "        WHERE id IN (SELECT playlist_scope_id FROM (SELECT playlist_scope_id AS playlist_scope_id,account_id AS account_id FROM playlists WHERE id=OLD.playlist_id AND playlist_scope_id IS NOT NULL AND account_id IS NOT NULL));UPDATE playlist_scopes SET library_revisions=json_patch(library_revisions,(\n"
        "        SELECT json_group_object(a.account_id,COALESCE(json_extract(library_revisions,'$.\"'||a.account_id||'\"'),0)+a.delta)\n"
        "        FROM (SELECT account_id,count(*) AS delta FROM (SELECT playlist_scope_id AS playlist_scope_id,account_id AS account_id FROM playlists WHERE id=NEW.playlist_id AND playlist_scope_id IS NOT NULL AND account_id IS NOT NULL)\n"
        "              WHERE playlist_scope_id=playlist_scopes.id GROUP BY account_id) a))\n"
        "        WHERE id IN (SELECT playlist_scope_id FROM (SELECT playlist_scope_id AS playlist_scope_id,account_id AS account_id FROM playlists WHERE id=NEW.playlist_id AND playlist_scope_id IS NOT NULL AND account_id IS NOT NULL)); END"
    ),
    'playlist_revision_playlists_delete': (
        "CREATE TRIGGER playlist_revision_playlists_delete AFTER DELETE ON playlists BEGIN UPDATE playlist_scopes SET library_revisions=json_patch(library_revisions,(\n"
        "        SELECT json_group_object(a.account_id,COALESCE(json_extract(library_revisions,'$.\"'||a.account_id||'\"'),0)+a.delta)\n"
        "        FROM (SELECT account_id,count(*) AS delta FROM (SELECT OLD.playlist_scope_id AS playlist_scope_id,OLD.account_id AS account_id WHERE OLD.playlist_scope_id IS NOT NULL AND OLD.account_id IS NOT NULL)\n"
        "              WHERE playlist_scope_id=playlist_scopes.id GROUP BY account_id) a))\n"
        "        WHERE id IN (SELECT playlist_scope_id FROM (SELECT OLD.playlist_scope_id AS playlist_scope_id,OLD.account_id AS account_id WHERE OLD.playlist_scope_id IS NOT NULL AND OLD.account_id IS NOT NULL)); END"
    ),
    'playlist_revision_playlists_insert': (
        "CREATE TRIGGER playlist_revision_playlists_insert AFTER INSERT ON playlists BEGIN UPDATE playlist_scopes SET library_revisions=json_patch(library_revisions,(\n"
        "        SELECT json_group_object(a.account_id,COALESCE(json_extract(library_revisions,'$.\"'||a.account_id||'\"'),0)+a.delta)\n"
        "        FROM (SELECT account_id,count(*) AS delta FROM (SELECT NEW.playlist_scope_id AS playlist_scope_id,NEW.account_id AS account_id WHERE NEW.playlist_scope_id IS NOT NULL AND NEW.account_id IS NOT NULL)\n"
        "              WHERE playlist_scope_id=playlist_scopes.id GROUP BY account_id) a))\n"
        "        WHERE id IN (SELECT playlist_scope_id FROM (SELECT NEW.playlist_scope_id AS playlist_scope_id,NEW.account_id AS account_id WHERE NEW.playlist_scope_id IS NOT NULL AND NEW.account_id IS NOT NULL)); END"
    ),
    'playlist_revision_playlists_update': (
        "CREATE TRIGGER playlist_revision_playlists_update AFTER UPDATE OF id,account_id,title,track_count,content_hash,first_seen,last_seen,last_changed,created_at,created_at_source,thumbnail,playlist_scope_id,is_current ON playlists BEGIN UPDATE playlist_scopes SET library_revisions=json_patch(library_revisions,(\n"
        "        SELECT json_group_object(a.account_id,COALESCE(json_extract(library_revisions,'$.\"'||a.account_id||'\"'),0)+a.delta)\n"
        "        FROM (SELECT account_id,count(*) AS delta FROM (SELECT OLD.playlist_scope_id AS playlist_scope_id,OLD.account_id AS account_id WHERE OLD.playlist_scope_id IS NOT NULL AND OLD.account_id IS NOT NULL)\n"
        "              WHERE playlist_scope_id=playlist_scopes.id GROUP BY account_id) a))\n"
        "        WHERE id IN (SELECT playlist_scope_id FROM (SELECT OLD.playlist_scope_id AS playlist_scope_id,OLD.account_id AS account_id WHERE OLD.playlist_scope_id IS NOT NULL AND OLD.account_id IS NOT NULL));UPDATE playlist_scopes SET library_revisions=json_patch(library_revisions,(\n"
        "        SELECT json_group_object(a.account_id,COALESCE(json_extract(library_revisions,'$.\"'||a.account_id||'\"'),0)+a.delta)\n"
        "        FROM (SELECT account_id,count(*) AS delta FROM (SELECT NEW.playlist_scope_id AS playlist_scope_id,NEW.account_id AS account_id WHERE NEW.playlist_scope_id IS NOT NULL AND NEW.account_id IS NOT NULL)\n"
        "              WHERE playlist_scope_id=playlist_scopes.id GROUP BY account_id) a))\n"
        "        WHERE id IN (SELECT playlist_scope_id FROM (SELECT NEW.playlist_scope_id AS playlist_scope_id,NEW.account_id AS account_id WHERE NEW.playlist_scope_id IS NOT NULL AND NEW.account_id IS NOT NULL)); END"
    ),
    'retained_playlist_revision_account_delete': (
        "CREATE TRIGGER retained_playlist_revision_account_delete BEFORE DELETE ON accounts\n"
        "            WHEN EXISTS(SELECT 1 FROM playlist_scopes\n"
        "                WHERE json_extract(library_revisions,'$.\"'||OLD.id||'\"') IS NOT NULL)\n"
        "            BEGIN SELECT RAISE(ABORT,'Account still owns playlist sync revisions'); END"
    ),
    'retained_playlist_revision_account_update': (
        "CREATE TRIGGER retained_playlist_revision_account_update BEFORE UPDATE OF id ON accounts\n"
        "            WHEN NEW.id IS NOT OLD.id AND EXISTS(SELECT 1 FROM playlist_scopes\n"
        "                WHERE json_extract(library_revisions,'$.\"'||OLD.id||'\"') IS NOT NULL)\n"
        "            BEGIN SELECT RAISE(ABORT,'Account still owns playlist sync revisions'); END"
    ),
    'retained_playlist_scope_revisions': (
        "CREATE TRIGGER retained_playlist_scope_revisions BEFORE DELETE ON playlist_scopes\n"
        "        WHEN EXISTS(SELECT 1 FROM json_each(OLD.library_revisions))\n"
        "        BEGIN SELECT RAISE(ABORT,'Playlist scope still owns sync revisions'); END"
    ),
}
REVISION_TRIGGERS = tuple(PREDECESSOR_TRIGGERS)


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith(('CREATE TABLE playlist_scopes (', 'CREATE TABLE "playlist_scopes" (')):
            sql = OLD_PLAYLIST_SCOPES_SQL
        result.append(sql)
    return (*result, CLEANUP_INDEX_SQL, *PREDECESSOR_TRIGGERS.values())


def _decode_json(raw, expected_type, message):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise MigrationError(message) from exc
    if not isinstance(value, expected_type):
        raise MigrationError(message)
    return value


def _timestamp_value(value, message):
    if value is None:
        return 0.0
    if type(value) in (int, float) and math.isfinite(value):
        return float(value)
    raise MigrationError(message)


def install(conn, _context):
    present_triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    if not set(REVISION_TRIGGERS) <= present_triggers:
        raise MigrationError('Incomplete playlist revision trigger inventory')
    if conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='index' AND name=?", (CLEANUP_INDEX_NAME,)
    ).fetchone() is None:
        raise MigrationError('Missing pending playlist cleanup index')

    # 1. playlist_scopes.cleanup_dismissals -> empty_ignored_at, tiny_ignored_at
    conn.execute(
        'ALTER TABLE playlist_scopes ADD COLUMN empty_ignored_at REAL '
        "CHECK(empty_ignored_at IS NULL OR (typeof(empty_ignored_at) IN ('integer','real') "
        'AND abs(empty_ignored_at)<=1.7976931348623157e308))'
    )
    conn.execute(
        'ALTER TABLE playlist_scopes ADD COLUMN tiny_ignored_at REAL '
        "CHECK(tiny_ignored_at IS NULL OR (typeof(tiny_ignored_at) IN ('integer','real') "
        'AND abs(tiny_ignored_at)<=1.7976931348623157e308))'
    )
    dismissal_updates = []
    for scope_id, raw in conn.execute(
        "SELECT id,cleanup_dismissals FROM playlist_scopes WHERE cleanup_dismissals<>'{}'"
    ).fetchall():
        dismissals = _decode_json(raw, dict, 'Invalid stored playlist cleanup dismissals')
        if not set(dismissals) <= {'empty', 'tiny'}:
            raise MigrationError('Invalid stored playlist cleanup dismissals')
        empty_at = (
            _timestamp_value(dismissals['empty'], 'Invalid stored playlist cleanup dismissals')
            if 'empty' in dismissals
            else None
        )
        tiny_at = (
            _timestamp_value(dismissals['tiny'], 'Invalid stored playlist cleanup dismissals')
            if 'tiny' in dismissals
            else None
        )
        dismissal_updates.append((empty_at, tiny_at, scope_id))
    if dismissal_updates:
        conn.executemany(
            'UPDATE playlist_scopes SET empty_ignored_at=?,tiny_ignored_at=? WHERE id=?',
            dismissal_updates,
        )

    # 2. playlist_scopes.cleanup_attempts -> WORKERS ('cleanup:playlists')
    cleanup_doc = {}
    for scope_id, remote, kind, scope_account_id, raw in conn.execute(
        "SELECT id,provider_playlist_id,kind,account_id,cleanup_attempts "
        "FROM playlist_scopes WHERE cleanup_attempts<>'{}' ORDER BY id"
    ).fetchall():
        attempts = _decode_json(raw, dict, 'Invalid stored playlist cleanup attempts')
        entries = {}
        for account_key, entry in attempts.items():
            if (not isinstance(entry, dict)
                    or type(entry.get('identity')) is not int
                    or str(entry['identity']) != account_key
                    or entry.get('ytm') != remote
                    or not isinstance(remote, str)
                    or not remote
                    or (kind == 'account' and scope_account_id != entry['identity'])
                    or type(entry.get('attempts')) is not int
                    or entry['attempts'] < 1
                    or entry.get('phase') not in (None, 'reconcile', 'backup', 'delete')
                    or any(type(entry.get(key)) not in (int, float) or not math.isfinite(entry[key])
                           for key in ('last_attempt_at', 'next_retry_at'))):
                raise MigrationError('Invalid stored playlist cleanup attempts')
            entries[account_key] = entry
        if entries:
            cleanup_doc[scope_id] = entries
    if cleanup_doc:
        WORKERS.write(conn, CLEANUP_DOCUMENT, cleanup_doc)
        if WORKERS.read(conn, CLEANUP_DOCUMENT) != cleanup_doc:
            raise MigrationError('Playlist cleanup attempt conversion was incomplete')

    # 3. playlist_scopes.tv_appends -> TV ('appends:<scope_id>')
    for scope_id, raw in conn.execute(
        'SELECT id,tv_appends FROM playlist_scopes WHERE tv_appends IS NOT NULL ORDER BY id'
    ).fetchall():
        checkpoints = _decode_json(raw, list, 'Invalid stored TV append checkpoints')
        if any(
            not isinstance(item, dict)
            or not isinstance(item.get('stream_token'), str)
            or not isinstance(item.get('request_id'), str)
            or item.get('state') not in ('pending', 'complete')
            or not isinstance(item.get('checkpoint'), dict)
            for item in checkpoints
        ):
            raise MigrationError('Invalid stored TV append checkpoints')
        if checkpoints:
            doc_name = f'appends:{scope_id}'
            TV.write(conn, doc_name, checkpoints)
            if TV.read(conn, doc_name) != checkpoints:
                raise MigrationError('TV append checkpoint conversion was incomplete')

    # 4. Drop retired index, 14 revision triggers, and 4 retired JSON columns
    conn.execute(f'DROP INDEX "{CLEANUP_INDEX_NAME}"')
    for name in REVISION_TRIGGERS:
        conn.execute(f'DROP TRIGGER "{name}"')
    conn.execute('ALTER TABLE playlist_scopes DROP COLUMN cleanup_dismissals')
    conn.execute('ALTER TABLE playlist_scopes DROP COLUMN library_revisions')
    conn.execute('ALTER TABLE playlist_scopes DROP COLUMN cleanup_attempts')
    conn.execute('ALTER TABLE playlist_scopes DROP COLUMN tv_appends')


def validate(conn):
    scope_cols = {row[1] for row in conn.execute('PRAGMA table_info(playlist_scopes)')}
    if ({'cleanup_dismissals', 'library_revisions', 'cleanup_attempts', 'tv_appends'} & scope_cols
            or not {'empty_ignored_at', 'tiny_ignored_at'} <= scope_cols):
        raise MigrationError('Playlist scope columns have not been converted')
    if conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='index' AND name=?", (CLEANUP_INDEX_NAME,)
    ).fetchone():
        raise MigrationError('Retired playlist cleanup index remains installed')
    if set(REVISION_TRIGGERS) & {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}:
        raise MigrationError('Playlist revision triggers remain installed')
