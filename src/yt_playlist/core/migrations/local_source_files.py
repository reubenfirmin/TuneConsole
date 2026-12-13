"""Preserve registered file revisions and captured metadata as whole file bodies."""
import json
import re

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.local_document_state import write_file
from yt_playlist.repos.state_document_files import LOCAL
from . import source_locators
from .drop_dead_schema_columns import _rewrite_table_sql

NAME = 'local_source_files'
OLD_COLUMNS = source_locators.COLUMNS[4:6]
LOCATOR = """CHECK(COALESCE(
    (source_type='youtube' AND video_id IS NOT NULL AND local_id IS NULL
        AND local_root IS NULL AND local_path IS NULL) OR
    (source_type='local' AND video_id IS NULL AND length(local_id)>0
        AND length(local_root)>0 AND length(local_path)>0) OR
    (source_type='unresolved' AND video_id IS NULL AND local_id IS NULL
        AND local_root IS NULL AND local_path IS NULL),0))"""


def predecessor(statements):
    result = []
    for sql in statements:
        if re.match(r'CREATE TABLE "?track_sources"? \(', sql):
            sql = sql.replace(', ' + LOCATOR, '', 1)
            start = sql.index('(') + 1
            sql = sql[:start] + ', '.join(OLD_COLUMNS) + ',' + sql[start:]
        result.append(sql)
    invalid = """NOT COALESCE((
        (NEW.source_type='youtube' AND NEW.video_id IS NOT NULL AND NEW.local_id IS NULL
            AND NEW.local_root IS NULL AND NEW.local_path IS NULL) OR
        (NEW.source_type='local' AND NEW.video_id IS NULL AND length(NEW.local_id)>0
            AND length(NEW.local_root)>0 AND length(NEW.local_path)>0
            AND NEW.local_revision IS NOT NULL AND NEW.local_details IS NOT NULL) OR
        (NEW.source_type='unresolved' AND NEW.video_id IS NULL AND NEW.local_id IS NULL
            AND NEW.local_root IS NULL AND NEW.local_path IS NULL)),0)"""
    for name, event in zip(source_locators.GUARDS, (
            'INSERT', 'UPDATE OF source_type,video_id,local_id,local_root,local_path,local_revision,local_details')):
        result.append(f'CREATE TRIGGER {name} BEFORE {event} ON track_sources WHEN {invalid} '
                      "BEGIN SELECT RAISE(ABORT,'Invalid source locator'); END")
    return tuple(result)


def install(conn, _context):
    for identity, revision, details in conn.execute(
            "SELECT local_id,local_revision,local_details FROM track_sources WHERE source_type='local'").fetchall():
        document = {'revision': json.loads(revision), 'details': json.loads(details)}
        write_file(conn, identity, document)
        if LOCAL.read(conn, 'file:' + identity) != document:
            raise MigrationError('Local source file conversion was incomplete')
    for name in source_locators.GUARDS:
        conn.execute(f'DROP TRIGGER {name}')
    conn.execute('ALTER TABLE track_sources DROP COLUMN local_revision')
    conn.execute('ALTER TABLE track_sources DROP COLUMN local_details')
    sql, = conn.execute("SELECT sql FROM sqlite_schema WHERE name='track_sources'").fetchone()
    end = sql.rindex(')')
    _rewrite_table_sql(conn, 'track_sources', ((sql, sql[:end] + ', ' + LOCATOR + sql[end:]),))
    if conn.execute('PRAGMA foreign_key_check').fetchone():
        raise MigrationError('Local source conversion contains a dangling relationship')


def validate(conn):
    if {'local_revision', 'local_details'} & {row[1] for row in conn.execute('PRAGMA table_info(track_sources)')}:
        raise MigrationError('Local source JSON remains in SQLite')
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND name IN (?,?)",
                    source_locators.GUARDS).fetchone():
        raise MigrationError('Local source locator triggers remain installed')
