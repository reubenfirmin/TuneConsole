"""Preserve whole provider responses in files, retaining queried scalar headers."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import PROVIDERS
from .drop_dead_schema_columns import _rewrite_table_sql

NAME = 'provider_document_files'
SIMILAR_TIME = 'lastfm_fetched_at REAL CHECK(lastfm_fetched_at IS NULL OR lastfm_similar_json IS NOT NULL)'
OLD_READY = "CHECK(status<>'ready' OR (outcome_json IS NOT NULL AND result_created_at IS NOT NULL AND result_order IS NOT NULL))"
NEW_READY = OLD_READY.replace('outcome_json IS NOT NULL AND ', '')
COLUMNS = {
    'artists': ('lastfm_similar_json TEXT',),
    'album_provider_ids': (
        "share_json TEXT CHECK(share_json IS NULL OR (json_valid(share_json) AND json_type(share_json)='object'))",
        "note_json TEXT CHECK(note_json IS NULL OR (length(CAST(note_json AS BLOB))<=1048576 AND json_valid(note_json) AND json_type(note_json)='object'))"),
    'album_description_requests': ("outcome_json TEXT CHECK(outcome_json IS NULL OR (length(CAST(outcome_json AS BLOB))<=262144\n                            AND json_valid(outcome_json) AND json_type(outcome_json)='object'))",),
}


def predecessor(statements):
    result = []
    for sql in statements:
        for table, columns in COLUMNS.items():
            if sql.startswith((f'CREATE TABLE {table} (', f'CREATE TABLE "{table}" (')):
                if table == 'artists':
                    sql = sql.replace('lastfm_fetched_at REAL', SIMILAR_TIME)
                elif table == 'album_description_requests':
                    sql = sql.replace(', outcome_status TEXT', '').replace(NEW_READY, OLD_READY)
                    sql = sql.replace('AND updated_at IS NULL AND result_created_at',
                                      'AND updated_at IS NULL AND outcome_json IS NULL AND result_created_at')
                start = sql.index('(') + 1
                sql = sql[:start] + ', '.join(columns) + ',' + sql[start:]
        result.append(sql)
    return tuple(result)


def install(conn, _context):
    conn.execute('ALTER TABLE album_description_requests ADD COLUMN outcome_status TEXT')
    for identity, raw in list(conn.execute('SELECT id,lastfm_similar_json FROM artists WHERE lastfm_similar_json IS NOT NULL')):
        _publish(conn, f'similar:{identity}', raw)
    for identity, note, share in list(conn.execute('SELECT provider_id,note_json,share_json FROM album_provider_ids')):
        for prefix, raw, ordering in (('note', note, 'note_output_order'), ('share', share, 'share_order')):
            if raw is not None:
                _publish(conn, f'{prefix}:{identity}', raw)
                conn.execute(f'UPDATE album_provider_ids SET {ordering}=COALESCE({ordering},0) WHERE provider_id=?', (identity,))
            else:
                conn.execute(f'UPDATE album_provider_ids SET {ordering}=NULL WHERE provider_id=?', (identity,))
    for identity, raw in list(conn.execute('SELECT id,outcome_json FROM album_description_requests WHERE outcome_json IS NOT NULL')):
        value = _publish(conn, f'description:{identity}', raw)
        conn.execute('UPDATE album_description_requests SET outcome_status=? WHERE id=?', (value.get('status'), identity))
    _rewrite_table_sql(conn, 'artists', ((SIMILAR_TIME, 'lastfm_fetched_at REAL'),))
    _rewrite_table_sql(conn, 'album_description_requests', (
        (OLD_READY, NEW_READY), ('AND updated_at IS NULL AND outcome_json IS NULL AND result_created_at',
                               'AND updated_at IS NULL AND result_created_at')))
    for table, columns in COLUMNS.items():
        for column in columns:
            conn.execute(f'ALTER TABLE {table} DROP COLUMN {column.split()[0]}')


def _publish(conn, name, raw):
    value = json.loads(raw)
    PROVIDERS.write(conn, name, value)
    if PROVIDERS.read(conn, name) != value:
        raise MigrationError('Provider response conversion was incomplete')
    return value


def validate(conn):
    for table, columns in COLUMNS.items():
        if {column.split()[0] for column in columns} & {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}:
            raise MigrationError('Provider response remains in SQLite')
