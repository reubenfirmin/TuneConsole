"""Keep annotation identity in SQL and its labels and captured evidence in files."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import ANNOTATIONS
from .drop_dead_schema_columns import _rewrite_table_sql

NAME = 'audio_annotation_files'
LABELS = "labels_json TEXT CHECK(json_valid(labels_json) AND json_type(labels_json)='array' OR labels_json IS NULL),"
ARCHIVE = "archive_json TEXT CHECK(json_valid(archive_json) AND json_type(archive_json)='object' OR archive_json IS NULL),"
CHECKS = (
    "CHECK((state='labeled')=(json_array_length(labels_json)>0)),",
    "CHECK(kind<>'feedback' OR json_array_length(labels_json)<=1),",
    'AND labels_json IS NULL AND archive_json IS NULL ',
    '\n        AND labels_json IS NOT NULL AND archive_json IS NOT NULL',
)


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith('CREATE TABLE audio_annotations ('):
            sql = sql.replace('unresolved_sample_count INTEGER', LABELS + '\n    ' + ARCHIVE + '\n    unresolved_sample_count INTEGER')
            sql = sql.replace("CHECK((kind='playback'", CHECKS[0] + '\n    ' + CHECKS[1] + "\n    CHECK((kind='playback'")
            sql = sql.replace('AND unresolved_sample_count=0)', 'AND labels_json IS NULL AND archive_json IS NULL AND unresolved_sample_count=0)')
            sql = sql.replace('AND state IS NOT NULL)))', 'AND state IS NOT NULL' + CHECKS[3] + ')))')
            # SQLite preserves the original newline before the closing parentheses.
            if CHECKS[3] not in sql:
                sql = sql.replace('AND state IS NOT NULL))', 'AND state IS NOT NULL' + CHECKS[3] + '))')
        result.append(sql)
    return tuple(result)


def install(conn, _context):
    for identity, labels, archive in conn.execute(
            "SELECT id,labels_json,archive_json FROM audio_annotations WHERE kind<>'playback'").fetchall():
        try:
            value = {'labels': json.loads(labels), 'archive': json.loads(archive)}
        except (ValueError, TypeError) as error:
            raise MigrationError('Invalid annotation document; source data was preserved') from error
        ANNOTATIONS.write(conn, f'annotation:{identity}', value)
        if ANNOTATIONS.read(conn, f'annotation:{identity}') != value:
            raise MigrationError('Annotation document conversion was incomplete')
    _rewrite_table_sql(conn, 'audio_annotations', tuple((check, '') for check in CHECKS))
    conn.execute('ALTER TABLE audio_annotations DROP COLUMN labels_json')
    conn.execute('ALTER TABLE audio_annotations DROP COLUMN archive_json')


def validate(conn):
    if {'labels_json', 'archive_json'} & {row[1] for row in conn.execute('PRAGMA table_info(audio_annotations)')}:
        raise MigrationError('Annotation documents remain in SQLite')
