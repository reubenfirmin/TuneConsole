"""Permit intentional repeated sources in ordered playlists."""

from ..schema_contract import MigrationError

NAME = 'playlist_occurrence_uniqueness'
INDEX = 'uq_playlist_remote_source'
PREDECESSOR_SQL = (
    'CREATE UNIQUE INDEX uq_playlist_remote_source ON '
    'playlist_items(playlist_id,track_source_id) WHERE recording_id IS NULL')


def install(conn, _context):
    conn.execute(f'DROP INDEX {INDEX}')


def validate(conn):
    if conn.execute('SELECT 1 FROM sqlite_schema WHERE type=? AND name=?',
                    ('index', INDEX)).fetchone():
        raise MigrationError('Playlist source uniqueness still forbids repeated occurrences')
