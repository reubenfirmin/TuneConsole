"""Add recording_id index on recording_aliases for alias lookups (#2386)."""
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions

NAME = 'recording_alias_index'
ADDED_INDEXES = (
    'ix_recording_aliases_recording',
)


def install(conn, _context):
    conn.execute(
        'CREATE INDEX IF NOT EXISTS ix_recording_aliases_recording '
        'ON recording_aliases(recording_id)'
    )


def validate(conn):
    if set(ADDED_INDEXES) != definitions(conn, ADDED_INDEXES).keys():
        raise MigrationError('Required recording alias query index is missing')
