"""Move verified AcousticBrainz classifier probabilities into numerical columns."""
import json
import math

from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_CLASSIFIER_COLUMNS
from yt_playlist.core.schema_contract import MigrationError
from .remove_vibe_artist_snapshots import view_sql as previous_view_sql

NAME = 'acousticbrainz_classifier_columns'
FIRST_COLUMN = ACOUSTICBRAINZ_CLASSIFIER_COLUMNS[0]
COLUMNS = tuple(
    f"{column} REAL CHECK({column} IS NULL OR "
    f"(typeof({column}) IN ('integer','real') AND {column} BETWEEN 0 AND 1))"
    for column in ACOUSTICBRAINZ_CLASSIFIER_COLUMNS
)
ALL_OR_NONE_CHECK = 'CHECK(' + ' AND '.join(
    f'({FIRST_COLUMN} IS NULL)=({column} IS NULL)'
    for column in ACOUSTICBRAINZ_CLASSIFIER_COLUMNS[1:]
) + ')'
TABLE_SQL = (
    'CREATE TABLE rec_musical_links ('
    'source_key TEXT NOT NULL REFERENCES rec_musical_sources(source_key),'
    'recording_id INTEGER NOT NULL REFERENCES recordings(id),'
    'delivery_id TEXT NOT NULL, '
    + ', '.join(COLUMNS)
    + f', {ALL_OR_NONE_CHECK},PRIMARY KEY(source_key,recording_id))'
)
OLD_TABLE_SQL = (
    'CREATE TABLE rec_musical_links ('
    'source_key TEXT NOT NULL REFERENCES rec_musical_sources(source_key),'
    'recording_id INTEGER NOT NULL REFERENCES recordings(id),'
    'delivery_id TEXT NOT NULL, acousticbrainz_classifiers TEXT,'
    'PRIMARY KEY(source_key,recording_id))'
)
INDEX = 'ix_musical_links_acousticbrainz_classifiers'
OLD_INDEX = (
    'CREATE UNIQUE INDEX ix_musical_links_acousticbrainz_classifiers\n'
    '        ON rec_musical_links(recording_id) WHERE acousticbrainz_classifiers IS NOT NULL'
)
NEW_INDEX = f'CREATE UNIQUE INDEX {INDEX} ON rec_musical_links(recording_id) WHERE {FIRST_COLUMN} IS NOT NULL'
RECORDING_INDEX = 'CREATE INDEX ix_musical_links_recording ON rec_musical_links(recording_id,source_key)'


def view_sql():
    return (
        previous_view_sql()
        .replace(',l.acousticbrainz_classifiers AS classifiers', '')
        .replace('WHERE l.acousticbrainz_classifiers IS NOT NULL', f'WHERE l.{FIRST_COLUMN} IS NOT NULL')
    )


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith(('CREATE TABLE rec_musical_links (', 'CREATE TABLE "rec_musical_links" (')):
            sql = OLD_TABLE_SQL
        elif sql.startswith('CREATE VIEW served_vibe_fits AS'):
            sql = previous_view_sql()
        elif sql.startswith(f'CREATE UNIQUE INDEX {INDEX}'):
            sql = OLD_INDEX
        result.append(sql)
    return tuple(result)


def install(conn, _context):
    count = len(ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
    cursor = conn.execute(
        'SELECT acousticbrainz_classifiers FROM rec_musical_links '
        'WHERE acousticbrainz_classifiers IS NOT NULL'
    )
    while batch := cursor.fetchmany(500):
        for raw, in batch:
            try:
                values = json.loads(raw)
            except (TypeError, ValueError) as exc:
                raise MigrationError('Invalid stored AcousticBrainz classifiers') from exc
            if (not isinstance(values, list) or len(values) != count
                    or any(type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1
                           for value in values)):
                raise MigrationError('Invalid stored AcousticBrainz classifiers')

    conn.execute(TABLE_SQL.replace('CREATE TABLE rec_musical_links (',
                                   'CREATE TABLE __new_rec_musical_links (', 1))
    columns = ','.join(ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
    extracted = ','.join(
        "CASE WHEN acousticbrainz_classifiers IS NOT NULL "
        f"THEN json_extract(acousticbrainz_classifiers,'$[{index}]') END"
        for index in range(count)
    )
    conn.execute(
        f'INSERT INTO __new_rec_musical_links(source_key,recording_id,delivery_id,{columns}) '
        f'SELECT source_key,recording_id,delivery_id,{extracted} FROM rec_musical_links'
    )
    comparisons = ' OR '.join(
        "(CASE WHEN old.acousticbrainz_classifiers IS NOT NULL "
        f"THEN json_extract(old.acousticbrainz_classifiers,'$[{index}]') END) IS NOT new.{column}"
        for index, column in enumerate(ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
    )
    if (conn.execute('SELECT count(*) FROM __new_rec_musical_links').fetchone()[0]
            != conn.execute('SELECT count(*) FROM rec_musical_links').fetchone()[0]
            or conn.execute(
                'SELECT 1 FROM rec_musical_links old LEFT JOIN __new_rec_musical_links new '
                'USING(source_key,recording_id) '
                f'WHERE new.source_key IS NULL OR new.delivery_id IS NOT old.delivery_id OR {comparisons} '
                'LIMIT 1').fetchone()):
        raise MigrationError('AcousticBrainz classifier conversion changed a saved probability')

    conn.execute('DROP VIEW served_vibe_fits')
    conn.execute('DROP TABLE rec_musical_links')
    conn.execute('ALTER TABLE __new_rec_musical_links RENAME TO rec_musical_links')
    conn.execute(RECORDING_INDEX)
    conn.execute(NEW_INDEX)
    conn.execute(view_sql())


def validate(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(rec_musical_links)')}
    if 'acousticbrainz_classifiers' in columns or not set(ACOUSTICBRAINZ_CLASSIFIER_COLUMNS) <= columns:
        raise MigrationError('AcousticBrainz classifiers have not been converted to numerical columns')
