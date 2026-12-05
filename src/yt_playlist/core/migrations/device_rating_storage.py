"""Admit a recording rating without a YouTube account or video."""

from .. import destination_schema
from ..schema_contract import MigrationError


NAME = 'device_recording_ratings'
INDEX = 'uq_device_recording_rating'


def install(conn, _context):
    statements = destination_schema.statements()
    legacy, = conn.execute('PRAGMA legacy_alter_table').fetchone()
    conn.execute('PRAGMA legacy_alter_table=ON')
    try:
        conn.execute('ALTER TABLE item_ratings RENAME TO item_ratings_before_device')
        conn.execute(next(sql for sql in statements if sql.startswith('CREATE TABLE item_ratings ')))
        columns = 'account_id,video_id,status,source,observed_at'
        conn.execute(f'INSERT INTO item_ratings({columns}) SELECT {columns} FROM item_ratings_before_device')
        conn.execute('DROP TABLE item_ratings_before_device')
    finally:
        conn.execute(f'PRAGMA legacy_alter_table={legacy}')
    conn.execute(next(sql for sql in statements if sql.startswith(f'CREATE UNIQUE INDEX {INDEX} ')))


def validate(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(item_ratings)')}
    if not {'recording_id', 'recording_reference'} <= columns:
        raise MigrationError('Device recording ratings are missing')
