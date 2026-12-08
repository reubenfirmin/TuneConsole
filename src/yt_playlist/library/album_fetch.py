"""Live album metadata, routed by album kind.

YouTube Music has two kinds of album: catalog releases (browse ids starting MPRE) and privately owned
releases, whose detail browse ids start with
FEmusic_library_privately_owned_release_detail. ytmusicapi's get_album() raises on any non-MPRE id
BEFORE it makes a request, so a privately owned release must go through the library endpoint instead.
That is the whole of #107: a privately owned release is never in saved_albums (saving means liking an
audioPlaylistId, which this kind of release lacks), so it also had no local fallback to save it, and the
page dead-ended on "Album unavailable".

Both endpoints return the fields callers need (title/thumbnails/artists/year, and tracks carrying
videoId/title/artists/duration), so callers do not care which one ran.
"""
from yt_playlist.util.music_catalog import OWNED_RELEASE_PREFIX, is_owned_youtube_album


def fetch_album(client, browse_id: str) -> dict:
    if is_owned_youtube_album(browse_id):
        return client.get_library_upload_album(browse_id)
    return client.get_album(browse_id)
