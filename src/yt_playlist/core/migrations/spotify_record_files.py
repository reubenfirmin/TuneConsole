"""Move complete Spotify receipts and reports out of settings."""
import json

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import SPOTIFY

NAME = 'spotify_record_files'
WHERE = "key IN ('spotify_import_report','spotify_import_current') OR key GLOB 'spotify_import_record:*' OR key GLOB 'spotify_transfer_record:*' OR key GLOB 'spotify_history_source:*'"


def install(conn, _context):
    for key, raw in list(conn.execute(f'SELECT key,value FROM settings WHERE {WHERE}')):
        try:
            value = json.loads(raw)
        except (TypeError, ValueError) as error:
            raise MigrationError('Invalid Spotify document; source data was preserved') from error
        # An unused identity counter has no file owner yet.
        if not (key.endswith(':next_id') and value == 1):
            SPOTIFY.write(conn, key, value)
            if SPOTIFY.read(conn, key) != value:
                raise MigrationError('Spotify document conversion was incomplete')
    conn.execute(f'DELETE FROM settings WHERE {WHERE}')


def validate(conn):
    if conn.execute(f'SELECT 1 FROM settings WHERE {WHERE}').fetchone():
        raise MigrationError('Spotify documents remain in settings')
