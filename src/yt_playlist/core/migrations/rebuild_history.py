"""Preserve copied rebuild receipts in the existing previous-history setting."""
import json

from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import objects


KEY = 'early_adopter_previous_history'
NUMBERED_TABLE = 'schema_migrations'
NUMBERED_RETIREMENT = 'retire_numbered_schema_history'
NUMBERED_ARCHIVE = 'installed_numbered_history'


def _archive(conn, copied):
    existing = conn.execute('SELECT value FROM settings WHERE key=?', (KEY,)).fetchone()
    try:
        previous = json.loads(existing[0]) if existing else {}
    except (ValueError, TypeError) as error:
        raise MigrationError('Invalid previous migration history') from error
    if not isinstance(previous, dict) or any(key in previous and previous[key] != rows for key, rows in copied.items()):
        raise MigrationError('Conflicting previous migration history')
    conn.execute('INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                 (KEY, json.dumps(previous | copied)))


def retire_numbered(conn, _context):
    rows = [list(row) for row in conn.execute(
        'SELECT version,name,applied_at FROM schema_migrations ORDER BY version')]
    _archive(conn, {NUMBERED_ARCHIVE: rows})
    conn.execute('DROP TABLE schema_migrations')


def validate_numbered_retirement(conn):
    if objects(conn, (NUMBERED_TABLE,)):
        raise MigrationError('Retired numbered migration history remains')
