"""Discard the obsolete snapshot-root projections after live groups cut over."""

from ..schema_contract import MigrationError

NAME = 'retire_group_evidence_views'
VIEWS = ('group_evidence_contexts', 'retained_group_evidence')


def install(conn, _context):
    # Saved choices keep their displayed descriptors in the evidence ledger.
    # These roots only pointed at the old immutable group publications.
    for name in VIEWS:
        conn.execute(f'DROP VIEW {name}')
    conn.execute("DELETE FROM settings WHERE key GLOB 'musical_group_evidence:*'")
    conn.execute("""UPDATE collection_file_writes
        SET display_manifest=json_remove(display_manifest,'$.group_roots')
        WHERE display_key GLOB 'prepared_home:*'
          AND json_type(display_manifest,'$.group_roots') IS NOT NULL""")


def validate(conn):
    if any(conn.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (name,)).fetchone()
           for name in VIEWS):
        raise MigrationError('Retired group evidence view remains')
    if conn.execute("SELECT 1 FROM settings WHERE key GLOB 'musical_group_evidence:*' LIMIT 1").fetchone():
        raise MigrationError('Retired group evidence root remains')
    if (
        conn.execute("SELECT 1 FROM sqlite_schema WHERE name='schema_changes'").fetchone()
        and conn.execute("SELECT 1 FROM schema_changes WHERE name='file_receipt_and_publication_cutover'").fetchone()
    ):
        from yt_playlist.repos.state_document_files import PREPARATION
        if any(isinstance(doc, dict) and 'group_roots' in doc
               for _, doc in PREPARATION.entries(conn, 'prepared_home:')):
            raise MigrationError('Retired group root remains in a Home manifest')
        return
    if conn.execute("""SELECT 1 FROM prepared_display_manifests
        WHERE key GLOB 'prepared_home:*' AND json_type(value,'$.group_roots') IS NOT NULL LIMIT 1""").fetchone():
        raise MigrationError('Retired group root remains in a Home manifest')
