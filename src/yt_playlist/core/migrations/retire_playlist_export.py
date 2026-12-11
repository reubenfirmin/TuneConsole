"""Remove the local export identity preference after retiring playlist export."""
from ..schema_contract import MigrationError

NAME = 'retire_playlist_export_identity'
SETTING = 'local_music_youtube_account'


def install(conn, _context):
    conn.execute('DELETE FROM settings WHERE key=?', (SETTING,))


def validate(conn):
    if conn.execute('SELECT 1 FROM settings WHERE key=?', (SETTING,)).fetchone():
        raise MigrationError('Retired playlist export identity remains installed')
