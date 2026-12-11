"""Keep whole-recording enrichment completions across successive worker runs."""
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions


NAME = 'enrichment_run_history'
COLUMN = "enrichment_run_history TEXT NOT NULL DEFAULT '[]' CHECK(json_type(enrichment_run_history)='array')"


def install(conn, _context):
    conn.execute('ALTER TABLE recordings ADD COLUMN ' + COLUMN)


def validate(conn):
    table = definitions(conn, ('recordings',)).get('recordings', '')
    if 'enrichment_run_history' not in table:
        raise MigrationError('Enrichment run history is missing from recordings')
