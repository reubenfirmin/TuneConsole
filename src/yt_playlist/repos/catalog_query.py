"""Shared catalog scope and coherent playback representatives."""


COLLECTION_ALBUMS_SQL = '''
    SELECT album_id FROM saved_album_memberships
    UNION
    SELECT at.album_id
    FROM playlist_tracks p JOIN album_tracks at ON at.entry_id=p.track_id
'''

EXPLICIT_TRACKS_SQL = (
    'SELECT t.* FROM catalog_tracks t JOIN track_sources e ON e.id=t.id WHERE e.library_origin IS NOT NULL'
)


def is_playable_sql(alias=''):
    prefix = alias + '.' if alias else ''
    return f"NULLIF(trim({prefix}video_id),'') IS NOT NULL AND COALESCE({prefix}available,1)<>0"


IS_PLAYABLE_SQL = is_playable_sql()


def playable_source_sql(alias='s'):
    """Audio availability on a source row; storage never changes recording rank."""
    return (f"(({alias}.source_type='local' AND {alias}.local_present=1 AND {alias}.available=1) "
            f"OR (NULLIF(trim({alias}.video_id),'') IS NOT NULL AND {alias}.effective_available IS NOT 0))")


def library_recordings_sql(recordings_sql='SELECT id,identity_key FROM recordings', *, include_listening=True):
    """One row per recording, optionally restricted to a caller's recording set."""
    flags = ('(d.has_saved_source OR d.has_eligible_listen OR d.in_collection_album)'
             if include_listening else '(d.has_saved_source OR d.in_collection_album)')
    if recordings_sql == 'SELECT id,identity_key FROM recordings':
        return (
            'SELECT d.id recording_id,d.identity_key FROM recordings d '
            f'WHERE d.redirect_recording_id IS NULL AND {flags}'
        )
    return (
        f'SELECT r.id recording_id,r.identity_key FROM ({recordings_sql}) r '
        'JOIN recordings d ON d.id=r.id '
        f'WHERE d.redirect_recording_id IS NULL AND {flags}'
    )


def library_tracks_sql(recordings_sql='SELECT id,identity_key FROM recordings', *, include_listening=True):
    """Source rows for the personal library, including alternative YouTube sources."""
    scope = library_recordings_sql(recordings_sql, include_listening=include_listening)
    return (f'SELECT t.*,({IS_PLAYABLE_SQL}) AS is_playable FROM catalog_tracks t '
            f'JOIN ({scope}) l ON l.recording_id=t.recording_id')


def enrichment_recordings_sql(recordings_sql='SELECT id,identity_key FROM recordings'):
    in_lib = '(d.has_saved_source OR d.has_eligible_listen OR d.in_collection_album)'
    if recordings_sql == 'SELECT id,identity_key FROM recordings':
        return (
            f'SELECT d.id AS recording_id,d.identity_key,{in_lib} in_library,'
            'd.discovery_entry_id IS NOT NULL in_discovery '
            'FROM recordings d '
            f'WHERE d.redirect_recording_id IS NULL AND ({in_lib} OR d.discovery_entry_id IS NOT NULL)'
        )
    return (
        f'WITH requested AS ({recordings_sql}) '
        f'SELECT r.id AS recording_id,r.identity_key,{in_lib} in_library,'
        'd.discovery_entry_id IS NOT NULL in_discovery '
        'FROM requested r JOIN recordings d ON d.id=r.id '
        f'WHERE d.redirect_recording_id IS NULL AND ({in_lib} OR d.discovery_entry_id IS NOT NULL)'
    )


def enrichment_tracks_sql(recordings_sql='SELECT id,identity_key FROM recordings', *, scope_sql=None):
    """One catalog input per eligible recording, with library inputs preferred."""
    scope_sql = scope_sql or enrichment_recordings_sql(recordings_sql)
    return f'''
        WITH scope AS ({scope_sql})
        SELECT t.*,s.recording_id queue_order,
               CASE WHEN s.in_library THEN 'library' ELSE 'discovery' END source,
               s.in_library,s.in_discovery,1 AS eligible_for_enrichment
        FROM scope s JOIN recordings d ON d.id=s.recording_id
        JOIN catalog_tracks t ON t.id=CASE WHEN s.in_library
            THEN (SELECT e.id FROM track_sources e WHERE e.recording_id=s.recording_id
                  ORDER BY (e.library_origin IS NOT NULL) DESC, (e.source_type='unresolved') ASC, e.id LIMIT 1)
            ELSE d.discovery_entry_id END
    '''


def playable_tracks_sql(eligible_sql=None, *, prefer_playback=False):
    """One complete source row per recording, across available audio storage.

    Scoped callers supply a SELECT of eligible tracks (with parameters bound by
    their caller). Never select a global representative and then filter away a
    recording whose other YouTube source was eligible for this account, artist or release.
    """
    if eligible_sql is None:
        eligible_sql = library_tracks_sql()
    preferred = 'MIN(t.id) FILTER (WHERE s.playback_preferred=1),' if prefer_playback else ''
    return (f'WITH eligible AS ({eligible_sql}) SELECT e.* FROM eligible e '
            f'WHERE e.id IN (SELECT COALESCE({preferred}MIN(t.id) FILTER (WHERE s.library_origin IS NOT NULL),MIN(t.id)) '
            'FROM eligible t JOIN track_sources s ON s.id=t.id '
            f"WHERE {playable_source_sql('s')} "
            'GROUP BY t.recording_id)')


LIBRARY_RECORDINGS_SQL = library_recordings_sql()
LIBRARY_TRACKS_SQL = library_tracks_sql()
PLAYABLE_LIBRARY_SQL = playable_tracks_sql()
ENRICHMENT_RECORDINGS_SQL = enrichment_recordings_sql()
ENRICHMENT_TRACKS_SQL = enrichment_tracks_sql()
