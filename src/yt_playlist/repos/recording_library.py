"""Current Library membership and enrichment queries by recording."""
from yt_playlist.repos.catalog_query import is_playable_sql
from yt_playlist.core.sql import chunked, in_placeholders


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


_SAVED = 'EXISTS(SELECT 1 FROM track_sources s WHERE s.recording_id=r.id AND s.library_origin IS NOT NULL)'
_LISTENED = '''EXISTS(
    SELECT 1 FROM play_events p INDEXED BY ix_play_event_recording_time
    WHERE p.recording_id=r.id AND p.day IS NOT NULL AND coalesce(p.is_generated,0)=0
      AND EXISTS(SELECT 1 FROM play_event_sources s WHERE s.event_id=p.id)
    UNION ALL
    SELECT 1 FROM listening_observations o INDEXED BY ix_listening_observation_recording_day
    WHERE o.recording_id=r.id AND o.day IS NOT NULL AND (
      o.source<>'ytm_history' OR NOT EXISTS (
        SELECT 1 FROM play_events p INDEXED BY ix_play_event_account_subject_time
        WHERE p.account_id=o.account_id AND p.recording_id=r.id AND p.day=o.day
          AND p.is_generated=1 AND EXISTS(SELECT 1 FROM play_event_sources s WHERE s.event_id=p.id)
        UNION ALL
        SELECT 1 FROM play_events p INDEXED BY ix_play_event_account_unresolved_time
        WHERE p.account_id=o.account_id AND p.unresolved_subject_key=r.identity_key
          AND p.recording_id IS NULL AND p.day=o.day AND p.is_generated=1
          AND EXISTS(SELECT 1 FROM play_event_sources s WHERE s.event_id=p.id)
      ) OR EXISTS (
        SELECT 1 FROM play_events p INDEXED BY ix_play_event_account_unresolved_time
        WHERE p.account_id=o.account_id AND p.unresolved_subject_key=r.identity_key
          AND p.recording_id IS NULL AND p.day=o.day AND coalesce(p.is_generated,0)=0
          AND EXISTS(SELECT 1 FROM play_event_sources s WHERE s.event_id=p.id)
      ) OR EXISTS (
        SELECT 1 FROM listening_observations i INDEXED BY ix_listening_observation_unresolved_day
        WHERE i.recording_id IS NULL AND i.unresolved_subject_key=r.identity_key
          AND i.day=o.day AND i.account_id=o.account_id AND i.source<>'ytm_history'
      )))'''
_COLLECTION = '''EXISTS(
    SELECT 1 FROM album_track_occurrences o JOIN albums a ON a.current_tracklist_id=o.tracklist_id
    WHERE o.recording_id=r.id AND (
      EXISTS(SELECT 1 FROM saved_album_memberships m WHERE m.album_id=a.id)
      OR EXISTS(SELECT 1 FROM album_tracks t JOIN playlist_tracks p ON p.track_id=t.entry_id WHERE t.album_id=a.id)
    ))'''


def affected(conn, *, entries=(), albums=(), tracklists=(), keys=(), playlists=(), include_albums=True,
             include_sources=True):
    """Capture subjects before destructive writes, then union with their replacements."""
    result = set()
    entries = set(entries)
    for page in chunked(list(playlists)):
        entries.update(row[0] for row in conn.execute(
            f'SELECT track_source_id FROM playlist_items WHERE playlist_id IN ({in_placeholders(page)})', page))
    entries.discard(None)
    album_ids = set(albums)
    for page in chunked(list(dict.fromkeys(entries))):
        marks = in_placeholders(page)
        if include_sources:
            result.update(r[0] for r in conn.execute(
                f'SELECT recording_id FROM track_sources WHERE id IN ({marks})', page))
        if include_albums:
            album_ids.update(r[0] for r in conn.execute(
                f'SELECT album_id FROM album_item_observations WHERE entry_id IN ({marks}) '
                'UNION SELECT t.album_id FROM album_occurrence_sources s '
                'JOIN album_track_occurrences o ON o.id=s.occurrence_id '
                'JOIN album_tracklists t ON t.id=o.tracklist_id '
                f'WHERE s.entry_id IN ({marks})', (*page, *page)))
    lists = set(tracklists)
    for page in chunked(list(album_ids)):
        lists.update(r[0] for r in conn.execute(
            f'SELECT current_tracklist_id FROM albums WHERE id IN ({in_placeholders(page)})', page))
    for page in chunked([value for value in lists if value is not None]):
        result.update(r[0] for r in conn.execute(
            f'SELECT recording_id FROM album_track_occurrences WHERE tracklist_id IN ({in_placeholders(page)})', page))
    for page in chunked(list(dict.fromkeys(keys))):
        result.update(r[0] for r in conn.execute(
            f'SELECT id FROM recordings WHERE identity_key IN ({in_placeholders(page)})', page))
    result.discard(None)
    return result


def refresh(conn, recordings=(), *, keys=(), saved=True, listened=True, collection=True):
    """Publish Library flags and distinct preparation requests in the writer transaction."""
    from yt_playlist.repos import content_work

    keys = set(keys)
    ids = set(recordings) | affected(conn, keys=keys)
    ids.discard(None)
    if not ids and not keys:
        return
    pending = set(keys)
    fields = [('has_saved_source', _SAVED, saved), ('has_eligible_listen', _LISTENED, listened),
              ('in_collection_album', _COLLECTION, collection)]
    fields = [(name, sql) for name, sql, enabled in fields if enabled]
    evidence = ','.join(f'{sql} {name}' for name, sql in fields)
    columns = ','.join(name for name, _ in fields)
    values = ','.join(f'e.{name}' for name, _ in fields)
    changed = ' OR '.join(f'recordings.{name} IS NOT e.{name}' for name, _ in fields)
    for page in chunked(sorted(ids)):
        marks = in_placeholders(page)
        pending.update(r[0] for r in conn.execute(
            f'SELECT identity_key FROM recordings WHERE id IN ({marks})', page))
        conn.execute(f'''WITH evidence AS (
            SELECT r.id,{evidence}
            FROM recordings r WHERE r.id IN ({marks})
        ) UPDATE recordings SET ({columns})=({values}) FROM evidence e
            WHERE recordings.id=e.id AND ({changed})''', page)
    refresh_discovery(conn, ids)
    content_work.enqueue(conn, sorted(key for key in pending if key is not None))


def refresh_discovery(conn, recordings):
    """Keep the existing Discovery projection alongside its membership owners."""
    for page in chunked(sorted(set(recordings) - {None})):
        conn.execute('UPDATE recordings SET is_discovery=(discovery_entry_id IS NOT NULL AND '
                     'NOT (has_saved_source OR in_collection_album)) '
                     f'WHERE id IN ({in_placeholders(page)}) AND is_discovery IS NOT '
                     '(discovery_entry_id IS NOT NULL AND NOT (has_saved_source OR in_collection_album))', page)


def refresh_listening(conn, subjects, *, keys=()):
    """Both resolved and unresolved evidence can change the same recording's eligibility."""
    subjects = list(subjects)
    refresh(conn, (row[0] for row in subjects if row[0] is not None),
            keys=set(keys) | {row[1] for row in subjects if row[1] is not None}, saved=False, collection=False)


def listening_subjects(conn, *, account=None):
    """Capture an account's subjects before calendar or source-wide changes."""
    where, args = ('', ()) if account is None else (' WHERE account_id=?', (account,))
    return conn.execute('SELECT recording_id,unresolved_subject_key FROM play_events' + where +
                        ' UNION SELECT recording_id,unresolved_subject_key FROM listening_observations' + where,
                        args * 2).fetchall()
