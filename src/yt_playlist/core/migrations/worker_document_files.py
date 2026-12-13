"""Cut over whole worker documents without introducing new SQL owners."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import WORKERS
from yt_playlist.repos.worker_documents import DEFAULTS

NAME = 'worker_document_files'


def install(conn, _context):
    for key in WORKERS.names:
        row = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        if row is None:
            continue
        try:
            value = json.loads(row[0])
        except (TypeError, ValueError) as error:
            raise MigrationError('Invalid worker document; source data was preserved') from error
        if key not in DEFAULTS or value != DEFAULTS[key]:
            WORKERS.write(conn, key, value)
            if WORKERS.read(conn, key) != value:
                raise MigrationError('Worker document conversion was incomplete')
        conn.execute('DELETE FROM settings WHERE key=?', (key,))


def validate(conn):
    if conn.execute(f'SELECT 1 FROM settings WHERE key IN ({",".join("?" for _ in WORKERS.names)})', WORKERS.names).fetchone():
        raise MigrationError('Worker documents remain in settings')
