"""Remove the empty generic proposal bucket after typed owners took over."""

from ..schema_contract import MigrationError


NAME = 'retire_generic_proposals'
TABLE_SQL = ("CREATE TABLE rec_proposals (\n"
             "  surface TEXT PRIMARY KEY NOT NULL,               -- 'fresh_songs' | 'discover'\n"
             "  payload TEXT NOT NULL,                  -- JSON, materialized by the rec worker (last-good serving)\n"
             "  built_at REAL\n"
             ")")


def install(conn, _context):
    # The preceding migrations moved every saved offer and output to its typed
    # owner. Refuse unexpected rows so a damaged predecessor cannot lose data.
    if conn.execute('SELECT 1 FROM rec_proposals LIMIT 1').fetchone():
        raise MigrationError('Generic proposal rows remain before retirement')
    conn.execute('DROP TABLE rec_proposals')


def validate(conn):
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='rec_proposals'").fetchone():
        raise MigrationError('Generic proposal table remains')
