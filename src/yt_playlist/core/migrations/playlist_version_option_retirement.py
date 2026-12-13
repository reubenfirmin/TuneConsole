"""Remove the playlist-wide version override while retaining every saved occurrence."""
import uuid

from yt_playlist.repos import collection_documents
from .collection_file_layout import read_old
from ..schema_contract import MigrationError


NAME = 'retire_playlist_version_option'
TABLES = ('playlist_scopes', 'playlists', 'road_trip_recipes')
COLUMN = 'allow_multiple_versions'
OPTION = ("allow_multiple_versions INTEGER NOT NULL DEFAULT 0\n"
          "            CHECK(typeof(allow_multiple_versions)='integer' AND allow_multiple_versions IN (0,1))")


def predecessor_sql(table, sql):
    if table == 'playlist_scopes':
        marker = ",CHECK((kind='account'"
        return sql.replace(marker, ', ' + OPTION + marker, 1)
    if table == 'playlists':
        marker = ', edit_undo TEXT'
        return sql.replace(marker,
            ', allow_multiple_versions INTEGER NOT NULL DEFAULT 0 '
            'CHECK(allow_multiple_versions IN (0,1))' + marker, 1)
    if table == 'road_trip_recipes':
        return sql[:-1] + ', ' + OPTION + ')'
    raise ValueError(table)


def _without_override(value):
    if isinstance(value, dict):
        return {key: _without_override(item) for key, item in value.items()
                if key not in ('allow_multiple', 'allow_multiple_versions')}
    if isinstance(value, list):
        return [_without_override(item) for item in value]
    return value


def _retire_documents(conn, table, kind, identity, revision, reference, condition):
    columns = ','.join((identity, *reference))
    for row in conn.execute(f'SELECT {columns} FROM {table} WHERE {condition}').fetchall():
        owner, filename, digest, size = row
        state = read_old(filename, digest, size, kind=kind, owner=owner)
        cleaned = _without_override(state)
        if cleaned == state:
            continue
        updated = collection_documents.publish(conn, kind, owner, cleaned)
        assignments = ','.join(f'{column}=?' for column in (*reference, revision))
        conn.execute(f'UPDATE {table} SET {assignments} WHERE {identity}=?',
                     (*updated, uuid.uuid4().hex, owner))


def install(conn, _context):
    # Undo remains useful after the option is removed. Keep its title and
    # occurrence snapshot, including source pins and deliberately repeated rows.
    conn.execute("UPDATE playlists SET edit_undo=json_remove(edit_undo,'$.allow_multiple') "
                 "WHERE edit_undo IS NOT NULL AND json_valid(edit_undo)")
    _retire_documents(conn, 'playlist_scopes', 'playlist-recipe', 'recipe_id', 'recipe_revision',
                      ('recipe_recovery_filename', 'recipe_recovery_digest', 'recipe_recovery_bytes'),
                      'recipe_revision IS NOT NULL')
    _retire_documents(conn, 'road_trip_recipes', 'road-trip-draft', 'draft_id', 'draft_revision',
                      ('recovery_filename', 'recovery_digest', 'recovery_bytes'), 'draft_id IS NOT NULL')
    for table in TABLES:
        conn.execute(f'ALTER TABLE {table} DROP COLUMN {COLUMN}')


def validate(conn):
    for table in TABLES:
        columns = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
        if COLUMN in columns:
            raise MigrationError(f'{table} retains the retired playlist version option')
    if 'edit_undo' in {row[1] for row in conn.execute('PRAGMA table_info(playlists)')} and conn.execute("SELECT 1 FROM playlists WHERE edit_undo IS NOT NULL "
                    "AND json_type(edit_undo,'$.allow_multiple') IS NOT NULL LIMIT 1").fetchone():
        raise MigrationError('Playlist undo retains the retired version option')
