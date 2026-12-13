"""Replace SQLite JSON taste group definitions and taste-axis graduation history."""
import json
import math

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import live_group_queries, taste_axes
from yt_playlist.repos.state_document_files import PREPARATION

NAME = 'taste_group_and_graduation_cutover'

NEW_TABLES = (
    'taste_axis_graduations',
)
NEW_INDEXES = (
    'ix_taste_axis_graduations_axis',
    'ix_taste_axis_graduations_created_at',
)

OLD_GRADUATION_HISTORY_COL = (
    "graduation_history TEXT NOT NULL DEFAULT '[]' CHECK(json_type(graduation_history)='array')"
)
OLD_CURRENT_DEFINITION_COL = (
    "current_definition TEXT CHECK(current_definition IS NULL OR json_type(current_definition)='object')"
)

GROUP_NAME_COL = 'name TEXT CHECK(name IS NULL OR length(name)>0)'
GROUP_DISPLAY_COL = 'display INTEGER CHECK(display IS NULL OR display IN (0,1))'
GROUP_NEW_COLS = f'{GROUP_NAME_COL}, {GROUP_DISPLAY_COL}'

PREDECESSOR_GRADUATIONS_VIEW = (
    'CREATE VIEW taste_axis_graduations AS\n'
    "        SELECT event.value->>0 AS id, a.id AS axis_id, CASE a.kind WHEN 'genre' THEN 'genre:'||a.genre_key "
    "WHEN 'family' THEN 'genre:'||a.family_key WHEN 'unresolved_genre' THEN 'genre:'||a.value ELSE a.value END AS axis,\n"
    '            event.value->>1 AS source, event.value->>2 AS score, event.value->>3 AS factor,\n'
    '            event.value->>4 AS new_weight, event.value->>5 AS created_at\n'
    '        FROM taste_axes a CROSS JOIN json_each(a.graduation_history) event\n'
    "        WHERE a.graduation_history<>'[]'"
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
        if sql.startswith(('CREATE TABLE taste_axes ', 'CREATE TABLE "taste_axes" ')):
            sql = sql.replace(
                'play_last_graduated_day TEXT,\n CHECK(',
                'play_last_graduated_day TEXT, ' + OLD_GRADUATION_HISTORY_COL + ',\n CHECK(',
                1,
            )
        elif sql.startswith(('CREATE TABLE taste_groups ', 'CREATE TABLE "taste_groups" ')):
            sql = sql.replace(', ' + GROUP_NEW_COLS + ')', ', ' + OLD_CURRENT_DEFINITION_COL + ')', 1)
        result.append(sql)
    return (*result, PREDECESSOR_GRADUATIONS_VIEW)


def _decode_json(raw, expected_type, message):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise MigrationError(message) from exc
    if not isinstance(value, expected_type):
        raise MigrationError(message)
    return value


def install(conn, _context):
    # 1. Replace taste_axes.graduation_history + taste_axis_graduations view + settings high-water
    raw_events = []
    max_id = 0
    for axis_id, raw_history in conn.execute(
        "SELECT id, graduation_history FROM taste_axes WHERE graduation_history<>'[]' ORDER BY id"
    ).fetchall():
        events = _decode_json(raw_history, list, 'Invalid stored taste_axes.graduation_history')
        for item in events:
            if (
                not isinstance(item, list)
                or len(item) != 6
                or not isinstance(item[1], str)
                or not item[1]
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in item[2:])
            ):
                raise MigrationError('Invalid stored taste-axis graduation tuple')
            if type(item[0]) is int and item[0] > max_id:
                max_id = item[0]
            raw_events.append((axis_id, item))

    conn.execute('DROP VIEW IF EXISTS taste_axis_graduations')
    conn.execute(
        '''CREATE TABLE taste_axis_graduations (
            id INTEGER PRIMARY KEY,
            axis_id INTEGER NOT NULL REFERENCES taste_axes(id),
            source TEXT NOT NULL CHECK(length(source)>0),
            score REAL NOT NULL CHECK(typeof(score) IN ('integer','real') AND abs(score)<=1.7976931348623157e308),
            factor REAL NOT NULL CHECK(typeof(factor) IN ('integer','real') AND abs(factor)<=1.7976931348623157e308),
            new_weight REAL NOT NULL CHECK(typeof(new_weight) IN ('integer','real') AND abs(new_weight)<=1.7976931348623157e308),
            created_at REAL NOT NULL CHECK(typeof(created_at) IN ('integer','real') AND abs(created_at)<=1.7976931348623157e308)
        )'''
    )
    conn.execute(
        'CREATE INDEX ix_taste_axis_graduations_axis ON taste_axis_graduations(axis_id)'
    )
    conn.execute(
        'CREATE INDEX ix_taste_axis_graduations_created_at '
        'ON taste_axis_graduations(created_at DESC, id DESC)'
    )

    seen_ids = set()
    rows = []
    fallbacks = []
    for axis_id, item in raw_events:
        raw_id, source, score, factor, weight, created_at = item
        if type(raw_id) is int and raw_id > 0 and raw_id not in seen_ids:
            seen_ids.add(raw_id)
            rows.append((raw_id, axis_id, source, float(score), float(factor), float(weight), float(created_at)))
        else:
            fallbacks.append((axis_id, source, float(score), float(factor), float(weight), float(created_at)))
    for axis_id, source, score, factor, weight, created_at in fallbacks:
        max_id += 1
        while max_id in seen_ids:
            max_id += 1
        seen_ids.add(max_id)
        rows.append((max_id, axis_id, source, score, factor, weight, created_at))

    for start in range(0, len(rows), 4096):
        conn.executemany(
            'INSERT INTO taste_axis_graduations(id,axis_id,source,score,factor,new_weight,created_at) '
            'VALUES (?,?,?,?,?,?,?)',
            rows[start:start + 4096],
        )
    conn.execute('DELETE FROM settings WHERE key=?', (taste_axes.GRADUATION_SERIAL,))
    conn.execute('ALTER TABLE taste_axes DROP COLUMN graduation_history')

    # 2. Replace taste_groups.current_definition with typed SQL columns + managed group_descriptions file
    conn.execute('ALTER TABLE taste_groups ADD COLUMN ' + GROUP_NAME_COL)
    conn.execute('ALTER TABLE taste_groups ADD COLUMN ' + GROUP_DISPLAY_COL)

    updates = []
    extras = {}
    for group_id, ext_key, raw_def in conn.execute(
        'SELECT id, external_key, current_definition FROM taste_groups '
        'WHERE current_definition IS NOT NULL ORDER BY id'
    ).fetchall():
        defn = _decode_json(raw_def, dict, 'Invalid stored taste_groups.current_definition')
        name = defn.get('name')
        if not isinstance(name, str) or not name:
            raise MigrationError('Stored current musical group has no display name')
        raw_display = defn.get('display', True)
        if not isinstance(raw_display, (bool, int)):
            raise MigrationError('Invalid stored musical group display flag')
        display = 1 if raw_display else 0
        updates.append((name, display, group_id))
        detail = {key: defn[key] for key in live_group_queries.EXTRA_FIELDS if key in defn}
        if detail:
            extras[ext_key] = detail

    if updates:
        conn.executemany('UPDATE taste_groups SET name=?, display=? WHERE id=?', updates)
    live_group_queries._write_extras(conn, extras)

    conn.execute('ALTER TABLE taste_groups DROP COLUMN current_definition')


def validate(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if not set(NEW_TABLES) <= tables:
        raise MigrationError('Relational taste_axis_graduations table is missing')
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='view' AND name='taste_axis_graduations'").fetchone():
        raise MigrationError('Retired JSON taste_axis_graduations view remains installed')
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
    if not set(NEW_INDEXES) <= indexes:
        raise MigrationError('Taste-axis graduation indexes are missing')
    axis_cols = {row[1] for row in conn.execute('PRAGMA table_info(taste_axes)')}
    if 'graduation_history' in axis_cols:
        raise MigrationError('Retired taste_axes.graduation_history JSON column remains installed')
    if conn.execute('SELECT 1 FROM settings WHERE key=?', (taste_axes.GRADUATION_SERIAL,)).fetchone():
        raise MigrationError('Retired taste-axis graduation serial remains in settings')
    group_cols = {row[1] for row in conn.execute('PRAGMA table_info(taste_groups)')}
    if 'current_definition' in group_cols or not {'name', 'display'} <= group_cols:
        raise MigrationError('Taste group columns have not been converted')
