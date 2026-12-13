"""Move fixed, SQL-ranked Vibe estimates into nullable recording columns."""
import json

from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_COLUMNS, ACOUSTICBRAINZ_VIBES
from yt_playlist.core.schema_contract import MigrationError
from .optimize_schema_views import served_vibe_fits_sql

NAME = 'acousticbrainz_score_columns'
COLUMNS = tuple(f"{column} REAL CHECK({column} IS NULL OR "
                f"(typeof({column}) IN ('integer','real') AND {column} BETWEEN 0 AND 1))"
                for column in ACOUSTICBRAINZ_COLUMNS)
OLD_COLUMN = ("acousticbrainz_estimates TEXT NOT NULL DEFAULT '{}' "
              "CHECK(json_type(acousticbrainz_estimates) IS 'object' AND "
              "json_remove(acousticbrainz_estimates,'$.cruise','$.release','$.relax',"
              "'$.uplift','$.energize','$.concentrate')='{}')")
INDEX = 'ix_recording_acousticbrainz_estimates'
OLD_INDEX = f"CREATE INDEX {INDEX} ON recordings(id) WHERE acousticbrainz_estimates<>'{{}}'"
PRESENT = '(' + ' OR '.join(column + ' IS NOT NULL' for column in ACOUSTICBRAINZ_COLUMNS) + ')'
NEW_INDEX = f'CREATE INDEX {INDEX} ON recordings(id) WHERE {PRESENT}'


def view_sql():
    old = served_vibe_fits_sql(provider_score='e.value')
    selected, fallback = old.split('    UNION ALL\n', 1)
    branches = []
    for vibe, column in zip(ACOUSTICBRAINZ_VIBES, ACOUSTICBRAINZ_COLUMNS):
        branch = fallback.replace('    JOIN json_each(r.acousticbrainz_estimates) e\n', '')
        branch = branch.replace("r.acousticbrainz_estimates<>'{}'", column + ' IS NOT NULL')
        branch = branch.replace('e.key', f"'{vibe}'").replace('e.value', 'r.' + column)
        branches.append(branch)
    return selected + '    UNION ALL\n' + '    UNION ALL\n'.join(branches)


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith('CREATE TABLE recordings ('):
            for declaration in COLUMNS:
                sql = sql.replace(', ' + declaration, '')
            start = sql.index('(') + 1
            sql = sql[:start] + OLD_COLUMN + ', ' + sql[start:]
        elif sql.startswith('CREATE VIEW served_vibe_fits AS'):
            sql = served_vibe_fits_sql(provider_score='e.value')
        elif sql.startswith(f'CREATE INDEX {INDEX} '):
            sql = OLD_INDEX
        result.append(sql)
    return tuple(result)


def install(conn, _context):
    conn.execute('DROP VIEW served_vibe_fits')
    conn.execute(f'DROP INDEX {INDEX}')
    for declaration in COLUMNS:
        conn.execute('ALTER TABLE recordings ADD COLUMN ' + declaration)
    columns = ','.join(ACOUSTICBRAINZ_COLUMNS)
    assignments = ','.join(column + '=?' for column in ACOUSTICBRAINZ_COLUMNS)
    extracted = ','.join(f"json_extract(acousticbrainz_estimates,'$.{vibe}')" for vibe in ACOUSTICBRAINZ_VIBES)
    cursor = conn.execute("SELECT id,acousticbrainz_estimates FROM recordings WHERE acousticbrainz_estimates<>'{}'")
    while batch := cursor.fetchmany(500):
        for recording, raw in batch:
            document = json.loads(raw)
            if (not isinstance(document, dict) or document.keys() - set(ACOUSTICBRAINZ_VIBES)
                    or any(type(score) not in (int, float) or not 0 <= score <= 1 for score in document.values())):
                raise MigrationError('Invalid stored AcousticBrainz estimate')
            # Preserve the values served by SQLite, whose decimal conversion
            # can differ by one floating-point step from Python's JSON reader.
            expected = tuple(conn.execute(f'SELECT {extracted} FROM recordings WHERE id=?', (recording,)).fetchone())
            conn.execute(f'UPDATE recordings SET {assignments} WHERE id=?', (*expected, recording))
            actual = conn.execute(f'SELECT {columns} FROM recordings WHERE id=?', (recording,)).fetchone()
            if tuple(actual) != expected:
                raise MigrationError('AcousticBrainz score conversion changed a saved score')
    conn.execute('ALTER TABLE recordings DROP COLUMN acousticbrainz_estimates')
    conn.execute(NEW_INDEX)
    conn.execute(view_sql())


def validate(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(recordings)')}
    if 'acousticbrainz_estimates' in columns or not set(ACOUSTICBRAINZ_COLUMNS) <= columns:
        raise MigrationError('AcousticBrainz estimates have not been converted to numerical columns')
