"""Shared completeness contract for cached membership and remote mutations."""
from yt_playlist.integrations.youtube_music_errors import LibrarySnapshotError, PlaylistSnapshot
from yt_playlist.controllers.youtube.accounts import account_access
from yt_playlist.util.retry import with_retry


def remote_items(detail):
    return [{'video_id': saved_video(track),
             'handle': track.get('setVideoId')} for track in detail['tracks']]


def read_playlist(client, playlist_id):
    """Retry incomplete provider reads as well as unavailable requests."""
    client = account_access(client)
    return with_retry(lambda: validate_playlist(client.get_playlist(playlist_id, limit=None)))


def saved_video(track):
    """Saved identity of this occurrence; videoId can be Music's playback substitute.

    The complete provider reader retains the original from explicit row evidence.
    This is not a global equivalence between the two YouTube videos.
    """
    return track.get('playlistVideoId') or track['videoId']


def http_status(exc):
    """Read the application's structured provider failure status."""
    if isinstance(exc, LibrarySnapshotError):
        return exc.status_code if exc.resource == 'playlist' and exc.page == 1 else None
    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    return status if status is not None else getattr(exc, 'code', None)


def playlist_if_present(client, playlist_id):
    """Return None for a 404; callers decide whether a missing read is conclusive."""
    client = account_access(client)
    try:
        detail = client.get_playlist(playlist_id, limit=None)
    except Exception as exc:
        if http_status(exc) == 404:
            return None
        raise
    return validate_playlist(detail)


class PlaylistAbsenceUncertain(ValueError):
    """A missing detail read conflicts with other current provider evidence."""


def playlist_in_library(client, playlist_id, *, certified=False):
    """Read the same account's complete playlist listing."""
    listing = account_access(client).get_library_playlists(limit=None)
    if (not isinstance(listing, list) or (certified and not isinstance(listing, PlaylistSnapshot))
            or any(not isinstance(row, dict) or not isinstance(row.get('playlistId'), str)
                   for row in listing)):
        raise ValueError('YouTube playlist listing is incomplete')
    return any(row['playlistId'] == playlist_id.removeprefix('VL') for row in listing)


def absence_after_missing_detail(client, playlist_id):
    """Return (confirmed absent, second detail) after an initial detail 404.

    A listed playlist or a successful second detail read contradicts that 404.
    Callers keep their saved operation pending until the contradiction clears.
    """
    if playlist_in_library(client, playlist_id):
        return False, None
    detail = playlist_if_present(client, playlist_id)
    return detail is None, detail


def is_complete_playlist(detail):
    """A readable page is authoritative only after all advertised items have arrived.

    Unavailable items can still occupy playlist positions. Mutations additionally
    require exact video IDs, checked by validate_playlist below.
    """
    if (not isinstance(detail, dict) or not isinstance(detail.get("tracks"), list)
            or any(not isinstance(t, dict) for t in detail["tracks"])
            or detail.get("error") or detail.get("continuation") or detail.get("continuations")
            or detail.get("status", "STATUS_SUCCEEDED") != "STATUS_SUCCEEDED"):
        return False
    count = detail.get("trackCount")
    audit = detail.get('_readAudit')
    if audit is not None and (not isinstance(audit, dict) or audit.get('exhausted') is not True
                              or audit.get('omitted') or audit.get('unidentified')):
        return False
    return count is None or (type(count) is int and count == len(detail["tracks"]))


def validate_playlist(detail):
    if not is_complete_playlist(detail):
        raise ValueError("YouTube did not return a complete playlist")
    tracks = detail["tracks"]
    if any(not isinstance(t, dict) or not isinstance(t.get("videoId"), str)
           or not t["videoId"].strip() for t in tracks):
        raise ValueError("YouTube returned an unidentified playlist item")
    return detail
