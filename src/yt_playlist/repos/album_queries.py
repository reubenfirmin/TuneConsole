"""Shared reads over album ownership and currently published tracklists."""
from yt_playlist.core.sql import chunked, in_placeholders

PRIMARY_IDS = "(SELECT provider,provider_id,album_id FROM album_provider_ids WHERE is_primary=1)"

FETCH_STATE = """(
    SELECT a.id album_id,t.fetched_at,1 complete,t.expected_count expected_track_count
    FROM albums a JOIN album_tracklists t ON t.id=a.current_tracklist_id WHERE t.status='complete'
)"""

TRACK_LINKS = """(
    SELECT min(t.id) id,p.provider_id browse_id,e.recording_id,t.entry_id,e.video_id,min(t.source) source
    FROM album_tracks t JOIN album_provider_ids p ON p.album_id=t.album_id AND p.provider='youtube'
    JOIN track_sources e ON e.id=t.entry_id GROUP BY p.provider_id,t.entry_id
)"""


def primary_id(conn, browse_id):
    row = conn.execute("SELECT preferred.provider_id FROM album_provider_ids p "
        "JOIN album_provider_ids preferred ON preferred.album_id=p.album_id "
        "AND preferred.provider=p.provider AND preferred.is_primary=1 "
        "WHERE p.provider='youtube' AND p.provider_id=?",
        (browse_id,)).fetchone()
    return row[0] if row else browse_id


def primary_ids(conn, browse_ids):
    """Resolve each YouTube album browse ID to its primary alias in bounded batches."""
    unique = list(dict.fromkeys(browse_ids))
    resolved = {bid: bid for bid in unique}
    for batch in chunked(unique):
        marks = in_placeholders(batch)
        for bid, preferred in conn.execute(
                "SELECT p.provider_id,preferred.provider_id FROM album_provider_ids p "
                "JOIN album_provider_ids preferred ON preferred.album_id=p.album_id "
                "AND preferred.provider=p.provider AND preferred.is_primary=1 "
                f"WHERE p.provider='youtube' AND p.provider_id IN ({marks})", batch):
            resolved[bid] = preferred
    return resolved

SAVED = f"""(
    SELECT p.provider_id browse_id,a.title,a.artist,a.year,a.type,a.thumbnail
    FROM albums a JOIN {PRIMARY_IDS} p ON p.album_id=a.id AND p.provider='youtube'
    WHERE EXISTS(SELECT 1 FROM saved_album_memberships m WHERE m.album_id=a.id)
)"""
