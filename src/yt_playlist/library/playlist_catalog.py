"""Catalog lookups for alternate recordings and missing track durations."""
import logging
import re

from yt_playlist.util.duration import parse_duration
from yt_playlist.util.retry import with_retry
from yt_playlist.util.thumbnails import best_thumb

logger = logging.getLogger(__name__)


def fetch_song_duration(client, video_id):
    """Read this video's duration for comparison or a playlist add, when available."""
    if not video_id:
        return None
    try:
        details = (with_retry(lambda: client.get_song(video_id)) or {}).get("videoDetails") or {}
        if details.get("videoId") != video_id:
            return None
        seconds = details.get("lengthSeconds")
        duration = int(seconds) if seconds not in (None, "") else None
        return duration if duration is not None and duration > 0 else None
    except Exception:
        logger.debug("duration lookup unavailable for %s", video_id, exc_info=True)
        return None


_PARENS_RE = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")


def _strip_parens(text):
    return _PARENS_RE.sub("", text or "").strip()


def search_versions(client, title, artist, exclude=None, limit=14):
    """Search unfiltered results first, then backfill missing durations from songs and videos."""
    base_title = _strip_parens(title) or title
    query = " ".join(part for part in (base_title, artist) if part).strip()
    out, failure = [], None
    for kind in (None, "songs", "videos"):
        try:
            results = with_retry(lambda filter=kind: client.search(query, filter=filter)) or []
        except Exception as exc:
            logger.warning("alternate-version search (%s) failed for %r", kind, query, exc_info=True)
            failure = exc
            results = []
        out = version_candidates([*out], results, kind=kind, exclude=exclude, limit=limit)
        if len(out) >= limit and all(candidate["duration"] is not None for candidate in out):
            break
    if failure is not None and not out:
        # A failed read does not establish that no other versions exist.
        raise failure
    return out


def version_candidates(previous, results, *, kind, exclude, limit):
    """Project one acquired search page; preserve YouTube source order and duration backfill."""
    out = [dict(candidate) for candidate in previous]
    by_video = {candidate['videoId']: candidate for candidate in out}
    for result in results:
        video = result.get("videoId")
        if not video or video == exclude:
            continue
        duration = result.get("duration_seconds") or parse_duration(result.get("duration"))
        candidate = by_video.get(video)
        tokens = result.get("feedbackTokens") or {}
        add_token = tokens.get("add") if isinstance(tokens.get("add"), str) and tokens.get("add") else ""
        remove_token = tokens.get("remove") if isinstance(tokens.get("remove"), str) and tokens.get("remove") else ""
        if candidate is not None:
            if candidate["duration"] is None and duration is not None:
                candidate["duration"] = duration
            if not candidate["add_token"] and add_token:
                candidate["add_token"] = add_token
            if not candidate["remove_token"] and remove_token:
                candidate["remove_token"] = remove_token
            continue
        if len(out) >= limit:
            continue
        album = result.get("album")
        is_video = (kind == "videos" or result.get("resultType") == "video"
                    or result.get("videoType") == "MUSIC_VIDEO_TYPE_UGC")
        candidate = {
            "videoId": video, "title": result.get("title", ""),
            "artist": ", ".join(artist.get("name", "") for artist in (result.get("artists") or [])
                                if artist.get("name")),
            "album": album.get("name") if isinstance(album, dict) else None,
            "album_browse": album.get("id") if isinstance(album, dict) else None,
            "duration": duration, "thumbnail": best_thumb(result.get("thumbnails")),
            "kind": "video" if is_video else "song",
            "add_token": add_token,
            "remove_token": remove_token}
        by_video[video] = candidate
        out.append(candidate)
    return out
