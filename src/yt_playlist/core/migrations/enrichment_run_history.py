"""Keep whole-recording enrichment completions across successive worker runs."""
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions


NAME = 'enrichment_run_history'
COLUMN = "enrichment_run_history TEXT NOT NULL DEFAULT '[]' CHECK(json_type(enrichment_run_history)='array')"


def install(conn, _context):
    conn.execute('ALTER TABLE recordings ADD COLUMN ' + COLUMN)


def validate(conn):
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='schema_changes'").fetchone():
        if conn.execute("SELECT 1 FROM schema_changes WHERE name='catalog_credits_and_relationships_cutover'").fetchone():
            return
    table = definitions(conn, ('recordings',)).get('recordings', '')
    if 'enrichment_run_history' not in table:
        raise MigrationError('Enrichment run history is missing from recordings')
