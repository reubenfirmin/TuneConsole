"""Retire the empty archive receipt view after journal SQL storage ended."""

from ..schema_contract import MigrationError


NAME = 'retire_archive_evidence_view'
VIEW_SQL = 'CREATE VIEW archive_evidence_files AS SELECT NULL AS filename WHERE 0'


def install(conn, _context):
    row = conn.execute("SELECT sql FROM sqlite_schema WHERE type='view' AND name='archive_evidence_files'").fetchone()
    if row is None or row[0] != VIEW_SQL:
        raise MigrationError('Unexpected archive evidence view before retirement')
    conn.execute('DROP VIEW archive_evidence_files')


def validate(conn):
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='archive_evidence_files'").fetchone():
        raise MigrationError('Archive evidence view remains')
