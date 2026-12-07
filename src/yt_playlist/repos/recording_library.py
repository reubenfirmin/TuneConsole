"""Current Library membership and enrichment queries by recording."""
from yt_playlist.repos.catalog_query import is_playable_sql


IN_LIBRARY_SQL = '(r.has_saved_source OR r.has_eligible_listen OR r.in_collection_album)'
_IN_LIBRARY = IN_LIBRARY_SQL
RECORDINGS_SQL = f'''
    SELECT r.id recording_id,r.identity_key FROM recordings r
    WHERE r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL}
'''
ENRICHMENT_SQL = f'''
    SELECT r.id recording_id,r.identity_key,{IN_LIBRARY_SQL} in_library,r.discovery_entry_id IS NOT NULL in_discovery
    FROM recordings r
    WHERE r.redirect_recording_id IS NULL AND ({IN_LIBRARY_SQL} OR r.discovery_entry_id IS NOT NULL)
'''
_TRACKS_FROM_FLAGS_SQL = f'''
    SELECT t.*,({is_playable_sql('t')}) AS is_playable
    FROM catalog_tracks t JOIN recordings r ON r.id=t.recording_id
    WHERE r.redirect_recording_id IS NULL AND
'''
TRACKS_SQL = _TRACKS_FROM_FLAGS_SQL + IN_LIBRARY_SQL
OWNED_TRACKS_SQL = _TRACKS_FROM_FLAGS_SQL + '(r.has_saved_source OR r.in_collection_album)'


def library_tracks_sql(*, where=None, include_playable=True):
    """Canonical Library tracks query (#1363), optionally narrowed by an extra predicate on t/r."""
    playable = f',({is_playable_sql("t")}) AS is_playable' if include_playable else ''
    predicate = f' AND ({where})' if where else ''
    return (
        f'SELECT t.*{playable} FROM catalog_tracks t JOIN recordings r ON r.id=t.recording_id '
        f'WHERE r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL}{predicate}'
    )


def local_playable_sql(alias):
    return (f"{alias}.source_type='local' AND "
            f"{alias}.local_present=1 AND {alias}.available=1")


def library_playback_sources_sql(source='all'):
    """Available registered local files and YouTube sources in the same Library scope."""
    youtube = is_playable_sql('t')
    local = local_playable_sql('s')
    playable = {'all': f'({youtube}) OR ({local})', 'local': local, 'youtube': youtube}[source]
    return f'''
        SELECT t.*, CASE WHEN {local} THEN s.local_id END AS local_id,
               s.source_type,s.playback_preferred,
               s.title AS source_title, s.artist AS source_artist, s.library_origin
        FROM ({TRACKS_SQL}) t JOIN track_sources s ON s.id=t.id
        WHERE {playable}
    '''
