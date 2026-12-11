"""Drop retired metadata_delivery_capture_allowed view (#2248)."""
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions

NAME = 'metadata_delivery_view_cleanup'
VIEW = 'metadata_delivery_capture_allowed'


def install(conn, _context):
    conn.execute(f'DROP VIEW IF EXISTS {VIEW}')


def validate(conn):
    if definitions(conn, (VIEW,)):
        raise MigrationError('Retired metadata_delivery_capture_allowed view remains')
