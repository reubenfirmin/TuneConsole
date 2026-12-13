"""Restore a preferred local identifier left behind by an album reassociation."""
from ..schema_contract import MigrationError

NAME = 'local_album_primary'


def install(conn, _context):
    conn.execute("""
        UPDATE album_provider_ids SET is_primary=1
        WHERE provider='local' AND provider_id IN (
            SELECT min(provider_id) FROM album_provider_ids
            WHERE provider='local' GROUP BY album_id HAVING sum(is_primary)=0
        )
    """)
    if conn.execute("""
        SELECT 1 FROM album_provider_ids WHERE provider='local'
        GROUP BY album_id HAVING sum(is_primary)<>1 LIMIT 1
    """).fetchone():
        raise MigrationError('Local album has no unique preferred identifier')


def validate(conn):
    # The full data check is part of schema_definition.validate.
    pass
