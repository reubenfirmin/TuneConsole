"""Discard source-sweep bookkeeping; completed metadata already has durable owners."""
from ..schema_contract import MigrationError

NAME = 'catalog_source_sweep_retirement'
SETTING = 'catalog_source_metadata_sweep'


def install(conn, _context):
    conn.execute('DELETE FROM settings WHERE key=?', (SETTING,))


def validate(conn):
    if conn.execute('SELECT 1 FROM settings WHERE key=?', (SETTING,)).fetchone():
        raise MigrationError('Source-sweep progress remains in settings')
