"""Remove indexes left behind after recommendation-policy archive retirement."""
from ..schema_contract import MigrationError


NAME = 'retire_recommendation_policy_archive_indexes'


def install(conn, _context):
    conn.execute('DROP INDEX IF EXISTS ix_archived_policy_file')
    conn.execute('DROP INDEX IF EXISTS ix_archived_policy_expiry')


def validate(conn):
    if conn.execute('''SELECT 1 FROM sqlite_schema WHERE type='index' AND (
        name GLOB 'ix_archived_policy_*' OR
        sql LIKE '%recommendation_policy_archive:%' OR
        sql LIKE '%recommendation_policy_body:%') LIMIT 1''').fetchone():
        raise MigrationError('Recommendation policy archive indexes remain')
