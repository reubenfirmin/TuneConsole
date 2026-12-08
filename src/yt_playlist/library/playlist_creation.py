"""Create ordinary playlists from selected songs, albums, and saved playlists."""

import json

from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.library.cleanup_analysis import SYSTEM_PLAYLIST_IDS
from yt_playlist.core.album_aliases import shareable_album_tracks
from yt_playlist.library.album_fetch import fetch_album
from yt_playlist.util.retry import with_retry
from yt_playlist.util.thumbnails import best_thumb
from yt_playlist.util.action_kinds import COPY_PLAYLIST


def _copy_entries(store, playlist_id):
    """Read ordered occurrences without losing repeats or exact source choices."""
    saved = store.playlists.device_playlist(playlist_id)
    if saved:
        return [(item['track_source_id'], item['recording_id'], item['recording_reference'],
                 item['playback_source_policy'], item['source_pin_id']) for item in saved['entries']]
    entries = []
    for source_id in store.playlists.get_playlist_track_ids(playlist_id):
        source = store.tracks.catalog_subject(source_id)
        if source:
            entries.append((source_id, source['recording_id'], None, None, None))
    return entries


def copy_playlist(store, playlist_ids, new_name, client, now) -> dict:
    """Copy ordered local occurrences into one new authoritative playlist."""
    pls = [p for p in (store.playlists.get_playlist(i) for i in playlist_ids) if p is not None]
    if not pls:
        raise ValueError("no playlists to copy")
    title = (new_name or "").strip() or (f"{pls[0].title} (copy)" if len(pls) == 1 else "Combined playlist")
    entries = []
    seen = set()
    for playlist in pls:
        source_seen = set()
        for entry in _copy_entries(store, playlist.id):
            if len(pls) > 1 and entry[1] in seen and entry[1] not in source_seen:
                continue
            entries.append(entry)
            source_seen.add(entry[1])
        # Deduplicate across selected playlists while retaining deliberate
        # repeats within the first playlist that contributes each recording.
        seen.update(source_seen)
    db_pid = store.playlists.create_device_playlist(title, entries,
                                                     account_id=pls[0].account_id, now=now)
    saved = store.playlists.device_playlist(db_pid)
    store.actions.record_action(COPY_PLAYLIST,
        json.dumps({'playlist_ids': [p.id for p in pls], 'source': ', '.join(p.title for p in pls),
                    'title': title, 'added': len(entries)}), '{}', 'executed',
        json.dumps({'local_copy': {'playlist_id': db_pid, 'revision': saved['content_hash']}}), now)
    return {"db_pid": db_pid, "new_ytm": None, "title": title, "added": len(entries),
            "skipped": 0, "skipped_video_ids": [], "from": len(pls)}

def create_playlist_from_song(store, name, track, now, account_id) -> dict:
    """Save the selected song locally for the ordinary mirror worker."""
    title = (name or "").strip()
    if not title or not track.get("videoId"):
        raise ActionInputError('song_playlist_name_required')
    return create_playlist_from_tracks(store, title, [track], now, account_id)


def create_playlist_from_tracks(store, name, tracks, now, account_id):
    """Save the complete ordered playlist, then let its mirror reconcile in the background."""
    title = (name or '').strip()
    if not title:
        raise ActionInputError('playlist_name_required')
    if not tracks or any(not track.get('videoId') for track in tracks):
        raise ActionInputError('playlist_tracks_required')
    db_pid = store.playlists.create_video_playlist(title, tracks, account_id=account_id, now=now)
    return {"added": len(tracks), "db_pid": db_pid, "new_ytm": None, "title": title}


def create_playlist_from_album(store, browse_id, name, client, now, account_id) -> dict:
    """Fetch album tracks and save their ordered local playlist."""
    a = with_retry(lambda: fetch_album(client, browse_id))
    if not a:
        raise ActionInputError('album_load_unavailable')
    artist = ", ".join(x.get("name", "") for x in (a.get("artists") or []) if x.get("name"))
    vids, seen, meta = [], set(), {}
    for t in shareable_album_tracks(a):
        v = t.get("videoId")
        if v and v not in seen:
            seen.add(v)
            vids.append(v)
            meta[v] = (t.get("title") or "", artist, a.get("title") or "")
    if not vids:
        raise ActionInputError('album_unplayable')
    title = (name or "").strip() or (a.get("title") or "Album playlist")
    thumb = best_thumb(a.get("thumbnails"))
    tracks = [{'videoId': video, 'title': meta[video][0], 'artist': meta[video][1],
               'album': meta[video][2], 'thumbnail': thumb} for video in vids]
    db_pid = store.playlists.create_video_playlist(title, tracks, account_id=account_id, now=now)
    return {"new_ytm": None, "db_pid": db_pid, "title": title, "added": len(tracks), "skipped": 0}

def copy_into_playlist(store, source_ids, target_id, client, now) -> dict:
    """Append missing recordings to an authoritative ordered playlist."""
    target = store.playlists.get_playlist(target_id)
    if target is None:
        raise ActionInputError('playlist_missing')
    if target.provider_playlist_id in SYSTEM_PLAYLIST_IDS:
        raise ActionInputError('playlist_regular_required')
    sources = [p for p in (store.playlists.get_playlist(i) for i in source_ids) if p is not None and p.id != target_id]
    if not sources:
        raise ActionInputError('playlist_sources_required')
    current = store.playlists.device_playlist(target_id)
    if current is None:
        raise ActionInputError('playlist_regular_required')
    present = {item['recording_id'] for item in current['entries']}
    entries = []
    skipped = 0
    for playlist in sources:
        source_seen = set()
        for entry in _copy_entries(store, playlist.id):
            if entry[1] in present and entry[1] not in source_seen:
                skipped += 1
                continue
            entries.append(entry)
            source_seen.add(entry[1])
        present.update(source_seen)
    if entries:
        store.playlists.edit_device_playlist(target_id, current['content_hash'], 'append', added=entries)
    return {"target_ytm": target.provider_playlist_id, "title": target.title, "added": len(entries),
            "skipped": skipped, "skipped_video_ids": [], "from": len(sources), "count": len(present)}

