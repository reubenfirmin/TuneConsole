"""Retain reversible YouTube source recording decisions alongside their identifier evidence."""

from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions


NAME = 'upload_recording_reviews'
COLUMN = "review_disposition TEXT CHECK(review_disposition IN ('confirmed','unlinked','undone'))"
INDEX = 'ix_upload_recording_reviews'


def install(conn, _context):
    conn.execute('ALTER TABLE recording_identifiers ADD COLUMN ' + COLUMN)
    conn.execute(f'''CREATE INDEX {INDEX} ON recording_identifiers(input_video_id,id DESC)
        WHERE scheme='musicbrainz' AND entity_type='recording' AND source='user' ''')


def validate(conn):
    if INDEX not in definitions(conn, (INDEX,)):
        raise MigrationError('YouTube source recording review storage is missing')
