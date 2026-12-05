"""Remove settings from the Taste Group rollout."""
from ..schema_contract import MigrationError

NAME = 'taste_group_rollout_settings'
_REMOVED = ('rec_group_shadow', 'rec_group_serving')


def install(conn, _context):
    conn.execute('DELETE FROM settings WHERE key IN (?,?)', _REMOVED)


def validate(conn):
    if conn.execute('SELECT 1 FROM settings WHERE key IN (?,?)', _REMOVED).fetchone():
        raise MigrationError('Retired Taste Group rollout settings remain installed')
