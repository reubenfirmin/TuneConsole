"""Catalog rows included in a portable Taste snapshot."""
from yt_playlist.repos import live_group_queries, recording_selection
from yt_playlist.repos.sql import chunked, in_placeholders


def playlist_tracks(conn, playlist_id):
    """Keep saved occurrence IDs beside their recording-level display metadata."""
    return [dict(row) for row in conn.execute('''
        SELECT i.id occurrence_id,t.identity_key key,t.video_id,t.title,t.artist
        FROM playlist_items i JOIN catalog_tracks t ON t.id=i.track_source_id
        WHERE i.playlist_id=? ORDER BY i.position,i.id
    ''', (playlist_id,))]


def confirmed_youtube_sources(conn, recording_ids):
    """Resolve local-backed catalog songs only through confirmed exact YouTube sources."""
    ids = sorted({int(recording) for recording in recording_ids if recording is not None})
    result = {}
    for batch in chunked(ids):
        slots = in_placeholders(batch)
        result.update((row['recording_id'], row['video_id']) for row in conn.execute(f'''
            SELECT r.id recording_id,({recording_selection.confirmed_exact_video_sql('r.id')}) video_id
            FROM recordings r WHERE r.id IN ({slots})
        ''', batch) if row['video_id'])
    return result


def saved_albums(conn):
    """Read Collection saves by album identity, including local-only releases."""
    return [dict(row) for row in conn.execute('''
        SELECT a.id,a.title,a.artist,COALESCE(a.year,'') year,a.type,a.thumbnail,
               (SELECT p.provider_id FROM album_provider_ids p
                WHERE p.album_id=a.id AND p.provider='youtube' AND p.is_primary=1
                ORDER BY p.provider_id LIMIT 1) browse
        FROM albums a
        WHERE EXISTS(SELECT 1 FROM saved_album_memberships m WHERE m.album_id=a.id)
        ORDER BY a.artist COLLATE NOCASE,a.title COLLATE NOCASE,a.id
    ''')]


def album_tracks(conn, album_id):
    """Keep tracklist order; a local source needs a reviewed exact YouTube source."""
    exact = recording_selection.confirmed_exact_video_sql('COALESCE(r.redirect_recording_id,r.id)')
    return conn.execute(f'''
        SELECT CASE WHEN local.id IS NULL AND remote.available IS NOT 0
                    THEN remote.video_id ELSE ({exact}) END video_id,
               o.captured_title,o.captured_credit
        FROM albums a JOIN album_track_occurrences o ON o.tracklist_id=a.current_tracklist_id
        LEFT JOIN track_sources local ON local.id=(SELECT MIN(s.entry_id)
            FROM album_occurrence_sources s WHERE s.occurrence_id=o.id AND s.provider='local')
        LEFT JOIN track_sources remote ON remote.id=(SELECT MIN(s.entry_id)
            FROM album_occurrence_sources s WHERE s.occurrence_id=o.id AND s.provider='youtube')
        LEFT JOIN recordings r ON r.id=COALESCE(local.recording_id,remote.recording_id,o.recording_id)
        WHERE a.id=? ORDER BY o.position IS NULL,o.position,o.id
    ''', (album_id,)).fetchall()


def served_vibes(conn):
    """Read one preferred retained fit per recording and Vibe for share export."""
    return conn.execute(
        'SELECT r.identity_key,fit.vibe,fit.score FROM served_vibe_fits fit '
        'JOIN recordings r ON r.id=fit.recording_id WHERE fit.support>0')


def current_groups(conn, keys):
    """Freeze current Library membership without carrying group publications."""
    return live_group_queries.member_keys(conn, keys)
