"""Remember complete provider answers about a track source's own metadata."""
from ..schema_contract import MigrationError

NAME = 'source_metadata_checked'
COLUMN = 'metadata_checked_at REAL'


def predecessor(statements):
    """Definitions as installed before the check time existed."""
    return tuple(sql.replace(', ' + COLUMN, '', 1) for sql in statements)


def install(conn, _context):
    conn.execute(f'ALTER TABLE track_sources ADD COLUMN {COLUMN}')


def validate(conn):
    if 'metadata_checked_at' not in {row[1] for row in conn.execute('PRAGMA table_info(track_sources)')}:
        raise MigrationError('Source metadata check time is missing')
