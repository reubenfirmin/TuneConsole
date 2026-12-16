"""Replace SQLite JSON discovery exposure maps and completed fetch-source arrays."""
import json
import math

from yt_playlist.core.schema_contract import MigrationError

NAME = 'discovery_exposure_cutover'

NEW_TABLES = (
    'discovery_impressions',
    'discovery_origin_fetches',
)
NEW_INDEXES = (
    'ix_discovery_origin_fetch_source',
)

OLD_DISCOVERY_VIEWS_COL = "discovery_views TEXT NOT NULL DEFAULT '{}' CHECK(json_type(discovery_views)='object')"
OLD_FETCH_SOURCES_COL = "fetch_sources TEXT NOT NULL DEFAULT '[]' CHECK(json_type(fetch_sources) IS 'array')"

ALBUM_FIRST_SHOWN_COL = (
    "discovery_first_shown REAL CHECK(discovery_first_shown IS NULL OR "
    "(typeof(discovery_first_shown) IN ('integer','real') AND abs(discovery_first_shown)<=1.7976931348623157e308))"
)
ALBUM_LAST_SHOWN_COL = (
    "discovery_last_shown REAL CHECK(discovery_last_shown IS NULL OR "
    "(typeof(discovery_last_shown) IN ('integer','real') AND abs(discovery_last_shown)<=1.7976931348623157e308))"
)
ALBUM_OFFERED_COUNT_COL = (
    "discovery_offered_count INTEGER NOT NULL DEFAULT 0 "
    "CHECK(typeof(discovery_offered_count)='integer' AND discovery_offered_count>=0)"
)
ALBUM_SUMMARY_COLS = ', '.join((ALBUM_FIRST_SHOWN_COL, ALBUM_LAST_SHOWN_COL, ALBUM_OFFERED_COUNT_COL))

DISCOVERED_ALBUMS_VIEW = (
    'CREATE VIEW discovered_albums AS\n'
    'SELECT p.provider_id browse_id,a.artist,a.title,a.year,a.thumbnail,a.discovery_found_at found_at,\n'
    '    a.discovery_last_shown last_shown,\n'
    '    COALESCE(g.name,a.unresolved_genre) genre,\n'
    '    a.discovery_first_shown first_shown,\n'
    '    a.discovery_offered_count offered_count,\n'
    '    a.earlier_offer_count legacy_offered_count,a.earlier_first_shown legacy_first_shown,\n'
    '    a.earlier_last_shown legacy_last_shown,\n'
    '    (SELECT artist_id FROM album_artists aa WHERE aa.album_id=a.id ORDER BY position LIMIT 1) artist_id\n'
    "FROM albums a JOIN album_provider_ids p ON p.album_id=a.id AND p.provider='youtube' AND p.is_primary=1\n"
    'LEFT JOIN genre_catalog g ON g.key=a.genre_key\n'
    'WHERE a.discovery_found_at IS NOT NULL'
)

PREDECESSOR_DISCOVERED_ALBUMS_VIEW = (
    'CREATE VIEW discovered_albums AS\n'
    'SELECT p.provider_id browse_id,a.artist,a.title,a.year,a.thumbnail,a.discovery_found_at found_at,\n'
    '    v.last_shown,\n'
    '    COALESCE(g.name,a.unresolved_genre) genre,\n'
    '    v.first_shown,\n'
    '    coalesce(v.offered_count,0) offered_count,\n'
    '    a.earlier_offer_count legacy_offered_count,a.earlier_first_shown legacy_first_shown,\n'
    '    a.earlier_last_shown legacy_last_shown,\n'
    '    (SELECT artist_id FROM album_artists aa WHERE aa.album_id=a.id ORDER BY position LIMIT 1) artist_id\n'
    "FROM albums a JOIN album_provider_ids p ON p.album_id=a.id AND p.provider='youtube' AND p.is_primary=1\n"
    'LEFT JOIN genre_catalog g ON g.key=a.genre_key\n'
    'LEFT JOIN (\n'
    '    SELECT a2.id album_id,min(e.atom) first_shown,max(e.atom) last_shown,count(*) offered_count\n'
    '    FROM albums a2 CROSS JOIN json_each(a2.discovery_views) e\n'
    "    WHERE a2.discovery_found_at IS NOT NULL AND a2.discovery_views<>'{}'\n"
    '    GROUP BY a2.id\n'
    ') v ON v.album_id=a.id\n'
    'WHERE a.discovery_found_at IS NOT NULL'
)


def predecessor(statements):
    skip_prefixes = (
        *(f'CREATE TABLE {t} ' for t in NEW_TABLES),
        *(f'CREATE TABLE "{t}" ' for t in NEW_TABLES),
        *(f'CREATE INDEX {ix} ' for ix in NEW_INDEXES),
        *(f'CREATE UNIQUE INDEX {ix} ' for ix in NEW_INDEXES),
    )
    result = []
    for sql in statements:
        if sql.startswith(skip_prefixes):
            continue
        if sql.startswith('CREATE VIEW discovered_albums '):
            sql = PREDECESSOR_DISCOVERED_ALBUMS_VIEW
        elif sql.startswith(('CREATE TABLE albums ', 'CREATE TABLE "albums" ')):
            sql = sql.replace(', ' + ALBUM_SUMMARY_COLS, ', ' + OLD_DISCOVERY_VIEWS_COL, 1)
        elif sql.startswith(('CREATE TABLE artists ', 'CREATE TABLE "artists" ')):
            sql = sql.replace(
                'AND discovery_recovery_bytes>0)))',
                'AND discovery_recovery_bytes>0)), ' + OLD_DISCOVERY_VIEWS_COL + ')',
                1,
            )
        elif sql.startswith(('CREATE TABLE recordings ', 'CREATE TABLE "recordings" ')):
            sql = sql.replace(
                'redirect_recording_id INTEGER REFERENCES recordings(id) CHECK(redirect_recording_id<>id), ',
                'redirect_recording_id INTEGER REFERENCES recordings(id) CHECK(redirect_recording_id<>id), '
                + OLD_DISCOVERY_VIEWS_COL + ', ',
                1,
            )
        elif sql.startswith(('CREATE TABLE discovery_origins ', 'CREATE TABLE "discovery_origins" ')):
            sql = sql.replace(
                'resolution_reason TEXT, takeout_import_id ',
                'resolution_reason TEXT, ' + OLD_FETCH_SOURCES_COL + ', takeout_import_id ',
                1,
            )
        result.append(sql)
    return tuple(result)


def _decode_json(raw, expected_type, message):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise MigrationError(message) from exc
    if not isinstance(value, expected_type):
        raise MigrationError(message)
    return value


def install(conn, _context):
    conn.execute(
        '''CREATE TABLE discovery_impressions (
            kind TEXT NOT NULL CHECK(kind IN ('track','artist','album')),
            subject_id INTEGER NOT NULL CHECK(typeof(subject_id)='integer' AND subject_id>0),
            view_id TEXT NOT NULL CHECK(length(view_id)>0),
            shown_at REAL NOT NULL CHECK(typeof(shown_at) IN ('integer','real') AND abs(shown_at)<=1.7976931348623157e308),
            PRIMARY KEY(kind,subject_id,view_id)
        ) WITHOUT ROWID'''
    )
    conn.execute(
        '''CREATE TABLE discovery_origin_fetches (
            origin_id INTEGER NOT NULL REFERENCES discovery_origins(id),
            source_kind TEXT NOT NULL CHECK(length(source_kind)>0),
            source_identifier TEXT NOT NULL CHECK(length(source_identifier)>0),
            PRIMARY KEY(origin_id,source_kind,source_identifier)
        ) WITHOUT ROWID'''
    )
    conn.execute(
        'CREATE INDEX ix_discovery_origin_fetch_source '
        'ON discovery_origin_fetches(source_kind,source_identifier)'
    )

    for col in (ALBUM_FIRST_SHOWN_COL, ALBUM_LAST_SHOWN_COL, ALBUM_OFFERED_COUNT_COL):
        conn.execute('ALTER TABLE albums ADD COLUMN ' + col)

    impression_rows = []
    owners = (
        ('track', 'recordings', 'discovery_entry_id IS NOT NULL'),
        ('artist', 'artists', 'discovery_candidate=1'),
        ('album', 'albums', 'discovery_found_at IS NOT NULL'),
    )
    for kind, table, candidate_filter in owners:
        summary_updates = []
        for subject_id, is_candidate, raw_views in conn.execute(
            f"SELECT id, ({candidate_filter}) AS is_candidate, discovery_views "
            f"FROM {table} WHERE discovery_views<>'{{}}' ORDER BY id"
        ).fetchall():
            views = _decode_json(raw_views, dict, f'Invalid stored {table}.discovery_views')
            if not views:
                continue
            times = []
            offered = 0
            for view_id, shown_at in views.items():
                if (
                    not isinstance(view_id, str)
                    or not view_id
                    or type(shown_at) not in (int, float)
                    or not math.isfinite(shown_at)
                ):
                    raise MigrationError(f'Invalid stored {table} discovery impression entry')
                ts = float(shown_at)
                impression_rows.append((kind, subject_id, view_id, ts))
                times.append(ts)
                if not view_id.startswith('play:'):
                    offered += 1
                if len(impression_rows) >= 4096:
                    conn.executemany(
                        'INSERT INTO discovery_impressions(kind,subject_id,view_id,shown_at) VALUES (?,?,?,?)',
                        impression_rows,
                    )
                    impression_rows.clear()
            if is_candidate:
                summary_updates.append((offered, min(times), max(times), subject_id))
        if summary_updates:
            conn.executemany(
                f'UPDATE {table} SET discovery_offered_count=?,discovery_first_shown=?,'
                'discovery_last_shown=? WHERE id=?',
                summary_updates,
            )

    if impression_rows:
        conn.executemany(
            'INSERT INTO discovery_impressions(kind,subject_id,view_id,shown_at) VALUES (?,?,?,?)',
            impression_rows,
        )

    fetch_rows = []
    for origin_id, raw_fetches in conn.execute(
        "SELECT id, fetch_sources FROM discovery_origins WHERE fetch_sources<>'[]' ORDER BY id"
    ).fetchall():
        entries = _decode_json(raw_fetches, list, 'Invalid stored discovery_origins.fetch_sources')
        seen = set()
        for pair in entries:
            if (
                not isinstance(pair, list)
                or len(pair) != 2
                or not isinstance(pair[0], str)
                or not pair[0]
                or not isinstance(pair[1], str)
                or not pair[1]
            ):
                raise MigrationError('Invalid stored discovery fetch-source tuple')
            key = (origin_id, pair[0], pair[1])
            if key not in seen:
                seen.add(key)
                fetch_rows.append(key)
                if len(fetch_rows) >= 4096:
                    conn.executemany(
                        'INSERT INTO discovery_origin_fetches(origin_id,source_kind,source_identifier) '
                        'VALUES (?,?,?)',
                        fetch_rows,
                    )
                    fetch_rows.clear()
    if fetch_rows:
        conn.executemany(
            'INSERT INTO discovery_origin_fetches(origin_id,source_kind,source_identifier) VALUES (?,?,?)',
            fetch_rows,
        )

    conn.execute('DROP VIEW discovered_albums')
    conn.execute(DISCOVERED_ALBUMS_VIEW)

    for table in ('recordings', 'artists', 'albums'):
        conn.execute(f'ALTER TABLE {table} DROP COLUMN discovery_views')
    conn.execute('ALTER TABLE discovery_origins DROP COLUMN fetch_sources')


def validate(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if not set(NEW_TABLES) <= tables:
        raise MigrationError('Relational discovery impression/fetch tables are missing')
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
    if not set(NEW_INDEXES) <= indexes:
        raise MigrationError('Discovery origin fetch-source index is missing')
    for table in ('recordings', 'artists', 'albums'):
        cols = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
        if 'discovery_views' in cols:
            raise MigrationError(f'Retired {table}.discovery_views JSON column remains installed')
        if not {'discovery_offered_count', 'discovery_first_shown', 'discovery_last_shown'} <= cols:
            raise MigrationError(f'Discovery summary columns are missing on {table}')
    origin_cols = {row[1] for row in conn.execute('PRAGMA table_info(discovery_origins)')}
    if 'fetch_sources' in origin_cols:
        raise MigrationError('Retired discovery_origins.fetch_sources JSON column remains installed')
