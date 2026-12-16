"""Preserve whole playlist edit snapshots in managed files."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import PLAYLIST_UNDO

NAME = 'playlist_undo_files'
COLUMN = "edit_undo TEXT CHECK(json_type(edit_undo) IS 'object' OR edit_undo IS NULL)"


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith(('CREATE TABLE playlists (', 'CREATE TABLE "playlists" (')):
            start = sql.index(',') + 1
            sql = sql[:start] + ' ' + COLUMN + ',' + sql[start:]
        result.append(sql)
    return tuple(result)


def install(conn, _context):
    for identity, raw in list(conn.execute('SELECT id,edit_undo FROM playlists WHERE edit_undo IS NOT NULL')):
        value = json.loads(raw)
        PLAYLIST_UNDO.write(conn, f'playlist:{identity}', value)
        if PLAYLIST_UNDO.read(conn, f'playlist:{identity}') != value:
            raise MigrationError('Playlist edit snapshot conversion was incomplete')
    conn.execute('ALTER TABLE playlists DROP COLUMN edit_undo')


def validate(conn):
    if any(row[1] == 'edit_undo' for row in conn.execute('PRAGMA table_info(playlists)')):
        raise MigrationError('Playlist edit snapshots remain in SQLite')
