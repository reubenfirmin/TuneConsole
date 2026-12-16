"""Preserve folder configuration and scan checkpoints outside settings."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import LOCAL

NAME = 'local_state_files'


def install(conn, _context):
    for key in LOCAL.names:
        row = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        if row is None:
            continue
        value = json.loads(row[0])
        if value:
            LOCAL.write(conn, key, value)
            if LOCAL.read(conn, key) != value:
                raise MigrationError('Local library document conversion was incomplete')
        conn.execute('DELETE FROM settings WHERE key=?', (key,))


def validate(conn):
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?,?)', LOCAL.names).fetchone():
        raise MigrationError('Local library documents remain in settings')
