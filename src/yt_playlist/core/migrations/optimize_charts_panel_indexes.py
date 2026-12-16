"""Add partial covering indexes for Charts panel queries."""
import re

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions

NAME = 'optimize_charts_panel_indexes'
_OBJECT = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|VIEW|TRIGGER|INDEX) ["`]?([^\s("`]+)')

INDEXES = {
    'ix_player_event_audible_playback': (
        'CREATE INDEX ix_player_event_audible_playback '
        'ON player_events(account_id, at, playlist_ytm_id) '
        'WHERE video_id IS NOT NULL '
        'AND COALESCE(muted,0)=0 AND COALESCE(tab_muted,0)=0 '
        'AND COALESCE(paused,0)=0 AND COALESCE(volume,1)>0 '
        "AND ((kind='tick' AND position>0) OR (kind='state' AND playback_state='playing'))"
    ),
    'ix_recordings_library_scope': (
        'CREATE INDEX ix_recordings_library_scope '
        'ON recordings(id, identity_key, effective_genre_key, effective_unresolved_genre) '
        'WHERE redirect_recording_id IS NULL '
        'AND (has_saved_source OR has_eligible_listen OR in_collection_album)'
    ),
    'ix_track_sources_recording_year': (
        'CREATE INDEX ix_track_sources_recording_year '
        'ON track_sources(recording_id, effective_mb_year) '
        "WHERE effective_mb_year IS NOT NULL AND effective_mb_year<>''"
    ),
}


def _object_name(sql):
    match = _OBJECT.match(sql)
    return match.group(1) if match else ''


def predecessor(statements):
    """Omit the C383 Charts partial covering indexes."""
    return tuple(sql for sql in statements if _object_name(sql) not in INDEXES)


def install(conn, _context):
    for sql in INDEXES.values():
        conn.execute(sql)


def validate(conn):
    installed = definitions(conn, tuple(INDEXES))
    missing = [name for name in INDEXES if name not in installed]
    if missing:
        raise MigrationError('Charts panel index is missing: ' + missing[0])
