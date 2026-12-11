"""Retire journal roots after their remaining entries lost their runtime owner."""

from ..schema_contract import MigrationError

NAME = 'retire_archive_publications'
KEYS = (
    'retained_workflow_publication',
    'retained_artist_publication',
    'retained_discovery_publication',
    'retained_metadata_publication',
)
SLOTS = ','.join('?' for _ in KEYS)


def install(conn, _context):
    # Discover offer views and earlier counts already live on their subjects.
    # Old unresolved map entries have no subject, so no current owner can read them.
    conn.execute(f'DELETE FROM settings WHERE key IN ({SLOTS})', KEYS)


def validate(conn):
    if conn.execute(f'SELECT 1 FROM settings WHERE key IN ({SLOTS}) LIMIT 1', KEYS).fetchone():
        raise MigrationError('Retired archive publication remains')
