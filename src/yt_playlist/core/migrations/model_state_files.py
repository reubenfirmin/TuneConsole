"""Preserve published content-model headers in managed files."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import MODEL_STATE

NAME = 'model_state_files'


def install(conn, _context):
    for key in MODEL_STATE.names:
        row = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        if row is None:
            continue
        value = json.loads(row[0])
        MODEL_STATE.write(conn, key, value)
        if MODEL_STATE.read(conn, key) != value:
            raise MigrationError('Content-model state conversion was incomplete')
        conn.execute('DELETE FROM settings WHERE key=?', (key,))


def validate(conn):
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?,?)', MODEL_STATE.names).fetchone():
        raise MigrationError('Content-model state remains in settings')
