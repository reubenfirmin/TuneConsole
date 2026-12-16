"""Parse Spotify Account Data archives, track normalization, and import state."""
from __future__ import annotations

import hashlib
import io
import json
import zipfile

from yt_playlist.core import recording_matching
from yt_playlist.util.matching import normalize
from yt_playlist.util.recording_names import title_parts


class SpotifyLibraryFormatError(ValueError):
    """The file is not a Spotify Account Data library export."""


_ZIP_MAGIC = b"PK\x03\x04"
_MEMBER_CAP = 64 * 1024 * 1024
_TOTAL_CAP = 128 * 1024 * 1024
_PLAYLIST_STATE = "spotify_library_imported_playlists"
_ALBUM_STATE = "spotify_library_imported_albums"
SPOTIFY_REPORT_SCHEMA = 7


def _json(raw, member):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise SpotifyLibraryFormatError(f"{member} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise SpotifyLibraryFormatError(f"{member} has an unexpected shape")
    return value


def _track(value):
    value = value or {}
    # Playlist files wrap the song in {"track": {...}}; YourLibrary uses flatter names.
    value = value.get("track") if isinstance(value.get("track"), dict) else value
    title = (value.get("trackName") or value.get("track") or value.get("name") or "").strip()
    artist = (value.get("artistName") or value.get("artist") or "").strip()
    album = (value.get("albumName") or value.get("album") or "").strip()
    uri = (value.get("trackUri") or value.get("uri") or "").strip()
    if not title or not artist:
        return None
    row = {"title": title, "artist": artist, "album": album, "uri": uri}
    if seconds := recording_matching.duration(value):
        row['duration_s'] = seconds
    return row


def load_spotify_library(raw) -> dict:
    """Parse Account Data into normalized playlists and saved albums without exposing profile data."""
    data = raw.encode() if isinstance(raw, str) else raw
    if not isinstance(data, (bytes, bytearray)) or not data.startswith(_ZIP_MAGIC):
        raise SpotifyLibraryFormatError("open the Spotify Account Data zip")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SpotifyLibraryFormatError("the zip could not be read") from exc
    members = [m for m in archive.infolist() if not m.is_dir() and m.filename.lower().endswith(".json")
               and (m.filename.rsplit("/", 1)[-1].lower().startswith("playlist")
                    or m.filename.rsplit("/", 1)[-1].lower().startswith("yourlibrary"))]
    if not members:
        raise SpotifyLibraryFormatError("no Spotify playlists or saved albums found")
    if any(m.file_size > _MEMBER_CAP for m in members) or sum(m.file_size for m in members) > _TOTAL_CAP:
        raise SpotifyLibraryFormatError("the Spotify library export is unreasonably large")

    playlists, albums = [], []
    total_bytes = 0
    try:
        with archive:
            for member in members:
                remaining = _TOTAL_CAP - total_bytes
                with archive.open(member) as stream:
                    raw_member = stream.read(min(_MEMBER_CAP, remaining) + 1)
                if len(raw_member) > _MEMBER_CAP or total_bytes + len(raw_member) > _TOTAL_CAP:
                    raise SpotifyLibraryFormatError("the Spotify library export is unreasonably large")
                total_bytes += len(raw_member)
                payload = _json(raw_member, member.filename)
                for p in payload.get("playlists") or []:
                    if not isinstance(p, dict) or not (p.get("name") or "").strip():
                        continue
                    tracks = []
                    for item in p.get("items") or []:
                        parsed = _track(item) if isinstance(item, dict) else None
                        if parsed:
                            tracks.append(parsed)
                    playlists.append({"name": p["name"].strip(), "description": p.get("description") or "",
                                      "tracks": tracks})
                for a in payload.get("albums") or []:
                    if not isinstance(a, dict):
                        continue
                    title = (a.get("album") or a.get("albumName") or a.get("name") or "").strip()
                    artist = (a.get("artist") or a.get("artistName") or "").strip()
                    uri = (a.get("uri") or a.get("albumUri") or "").strip()
                    if title and artist:
                        album = {"title": title, "artist": artist, "uri": uri}
                        year = str(a.get("releaseDate") or a.get("year") or "")[:4]
                        if len(year) == 4 and year.isdecimal():
                            album["year"] = year
                        albums.append(album)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError) as exc:
        raise SpotifyLibraryFormatError("the zip could not be read") from exc
    return {"playlists": playlists, "albums": albums}


def _fingerprint(prefix, *parts):
    body = "\0".join(str(p) for p in parts)
    return prefix + ":" + hashlib.sha256(body.encode()).hexdigest()


def _spotify_url(uri, kind):
    """Convert a canonical export URI into an open.spotify.com URL; reject other URI shapes."""
    prefix = f"spotify:{kind}:"
    item_id = uri[len(prefix):] if isinstance(uri, str) and uri.startswith(prefix) else ""
    return f"https://open.spotify.com/{kind}/{item_id}" if item_id.isalnum() else None


def _load_state(store, key):
    try:
        value = json.loads(store.settings.get_setting(key) or "[]")
        return set(value) if isinstance(value, list) else set()
    except (TypeError, ValueError):
        return set()


def _save_state(store, key, values):
    store.settings.set_setting(key, json.dumps(sorted(values)))


def _song_key(title, artist):
    return recording_matching.title_key({'title': title}), tuple(sorted(recording_matching.artists({'artist': artist})))


def recording_match(results, row):
    return recording_matching.select(row, results, youtube=True)


def source_description(source, facts):
    """Add Spotify's current credits and duration without replacing an explicit version."""
    source = dict(source)
    if facts:
        source.update({key: facts[key] for key in ('duration_s', 'artists') if facts.get(key)})
        exported_version = title_parts(source)[1]
        current_version = title_parts(facts)[1]
        if (facts.get('title') and recording_matching.title_key({'title': exported_version})
                == recording_matching.title_key({'title': current_version})):
            source['provider_title'] = facts['title']
    return source


def playlist_fingerprint(playlist):
    """The export's ordered source occurrences identify one import receipt."""
    return _fingerprint('playlist', normalize(playlist['name']), *[
        row.get('uri') or str(_song_key(row['title'], row['artist'])) for row in playlist['tracks']])


def _playlist_transfers(store, account_id):
    key = f"{_PLAYLIST_STATE}:{account_id}"
    value = json.loads(store.settings.get_setting(key) or "{}")
    return key, value


def retained_recording(source, receipt, position, matcher):
    """Reuse a previously selected occurrence, without making another decision.

    The receipt is already scoped to this destination and exact ordered export.
    Its journalled slot is useful completed work even if a later lookup failed.
    A missing catalog source falls through to ordinary resolution; a video ID
    alone must not fabricate a recording description or artist attribution.
    """
    slots = receipt.get('source_video_ids') or []
    if position >= len(slots) or not (candidate := matcher.by_video.get(slots[position])):
        return None
    sources = (receipt.get('source') or {}).get('tracks') or []
    if position < len(sources):
        source = source_description(source, sources[position])
    decisions = receipt.get('decisions') or []
    comparisons = decisions[position].get('comparisons', []) if position < len(decisions) else []
    return {'source': source, 'status': 'matched', 'match': recording_matching.youtube_row(candidate),
            'comparisons': comparisons}
