"""Add missing query indexes and drop duplicate redundant indexes (#2233)."""
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions

NAME = 'query_index_cleanup'
ADDED_INDEXES = (
    'ix_rec_feedback_recording',
    'ix_item_ratings_recording',
    'ix_spotify_history_artist',
    'ix_albums_title_nocase',
    'ix_album_item_observations_provider',
)
DROPPED_INDEXES = (
    'ix_youtube_recording',
    'idx_genre_alias_genre',
)


def install(conn, _context):
    conn.execute('CREATE INDEX IF NOT EXISTS ix_rec_feedback_recording ON rec_feedback(recording_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS ix_item_ratings_recording ON item_ratings(recording_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS ix_spotify_history_artist ON spotify_history_listens(artist_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS ix_albums_title_nocase ON albums(title COLLATE NOCASE)')
    conn.execute('CREATE INDEX IF NOT EXISTS ix_album_item_observations_provider ON album_item_observations(provider)')
    conn.execute('DROP INDEX IF EXISTS ix_youtube_recording')
    conn.execute('DROP INDEX IF EXISTS idx_genre_alias_genre')


def validate(conn):
    if set(ADDED_INDEXES) != definitions(conn, ADDED_INDEXES).keys():
        raise MigrationError('Required query performance index is missing')
    if definitions(conn, DROPPED_INDEXES):
        raise MigrationError('Duplicate redundant index remains')
