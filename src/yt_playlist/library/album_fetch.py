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
from yt_playlist.core.action_errors import ActionInputError

OWNED_RELEASE_PREFIX = "FEmusic_library_privately_owned_release_detail"


def is_owned_youtube_album(browse_id: str | None) -> bool:
    return (browse_id or "").startswith(OWNED_RELEASE_PREFIX)


def fetch_album(client, browse_id: str) -> dict:
    if is_owned_youtube_album(browse_id):
        return client.get_library_upload_album(browse_id)
    return client.get_album(browse_id)


def shareable_album_tracks(album):
    """A complete ordered response, with a shareable video for every advertised track.

    Neither album endpoint has a supported generic continuation API here. Decline unfinished
    responses rather than exporting a prefix or silently dropping unsupported/unavailable items.
    """
    tracks = album.get("tracks") if isinstance(album, dict) else None
    if not isinstance(tracks, list) or not tracks or album.get("continuation") or album.get("continuations"):
        raise ActionInputError('album_tracklist_unavailable')
    count = album.get("trackCount")
    if count is not None:
        try:
            complete = int(str(count).replace(",", "")) == len(tracks)
        except (TypeError, ValueError):
            complete = False
        if not complete:
            raise ActionInputError('album_tracklist_incomplete')
    if any(not isinstance(track, dict) or not isinstance(track.get("videoId"), str)
           or not track["videoId"].strip() for track in tracks):
        raise ActionInputError('album_unshareable')
    return tracks
