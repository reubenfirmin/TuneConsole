"""Require the file-owner cutover before recording the completed migration."""
from yt_playlist.core.schema_contract import MigrationError

NAME = 'compact_choice_capture'


def install(conn, context):
    if context.prepared is None and conn.execute('SELECT 1 FROM recordings LIMIT 1').fetchone():
        raise MigrationError('Choice capture must be converted before cutover')


def validate(conn):
    pass  # This migration changes FAO records, not the relational schema.
