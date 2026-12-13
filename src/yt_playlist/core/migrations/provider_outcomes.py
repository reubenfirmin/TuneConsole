"""Keep completed provider results independently of expiring answer files."""
from yt_playlist.core.schema_contract import MigrationError

NAME = 'provider_outcomes'
COLUMN = "outcomes TEXT NOT NULL DEFAULT '[]' CHECK(json_type(outcomes) IS 'array')"


def install(conn, _context):
    conn.execute('ALTER TABLE enrichment_provider_state ADD COLUMN ' + COLUMN)


def validate(conn):
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='enrichment_provider_outcomes'"
    ).fetchone() is not None
    if not has_table and 'outcomes' not in {row[1] for row in conn.execute('PRAGMA table_info(enrichment_provider_state)')}:
        raise MigrationError('Missing completed provider outcomes')
