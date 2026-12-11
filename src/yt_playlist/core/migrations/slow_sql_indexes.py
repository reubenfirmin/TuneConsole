"""Add partial covering indexes for measured audio vibes and video ratings (#2266)."""
from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions

NAME = 'slow_sql_indexes'
ADDED_INDEXES = (
    'ix_recording_vibes_audio_measurement',
    'ix_item_ratings_video',
)


def install(conn, _context):
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_recording_vibes_audio_measurement "
        "ON recording_vibes(vibe, recording_id, score) "
        "WHERE source='audio_measurement' AND support>0"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_item_ratings_video "
        "ON item_ratings(video_id) "
        "WHERE video_id IS NOT NULL"
    )


def validate(conn):
    if set(ADDED_INDEXES) != definitions(conn, ADDED_INDEXES).keys():
        raise MigrationError('Required slow-SQL query performance index is missing')
