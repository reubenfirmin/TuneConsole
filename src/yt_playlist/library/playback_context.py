"""Relate actual audio to an existing queue without changing either identity.

YouTube may substitute another upload or performance. This is context matching,
not recording association: callers retain the observed source for Now Playing
and listening history, and the saved occurrence for queue position.
"""
from yt_playlist.controllers.recording_matching import RecordingMatcher
from yt_playlist.util.matching import artist_key, normalize


def normalize_playlist_id(value):
    """Strip YouTube Music watch/browse prefixes while keeping app scopes intact."""
    if not value:
        return ''
    return value.removeprefix('RDAMPL').removeprefix('VL')


def observation(body):
    """Use one shape for sensor frames and captured player snapshots."""
    item = body.get('queue_item') or body.get('queueItem') or {}
    raw_ids = item.get('video_ids') or item.get('videoIds')
    candidates = [item.get('video_id') or item.get('videoId'), *(raw_ids if isinstance(raw_ids, (list, tuple)) else ())]
    counterparts = tuple(dict.fromkeys(
        vid for vid in candidates if isinstance(vid, str) and 0 < len(vid) <= 128
    ))[:8]
    return {
        'video': body.get('video_id') or body.get('videoId'),
        'playlist': body.get('playlist_ytm_id') or body.get('playlist') or '',
        'context_playlist': body.get('playlist_context') or body.get('playlistContext') or '',
        'counterpart': counterparts[0] if counterparts else None,
        'counterparts': counterparts,
        'counterpart_playlist': item.get('playlist') or '', 'index': item.get('index'),
        'title': body.get('title'), 'artist': body.get('artist'),
        'duration': body.get('duration'), 'album': body.get('album'),
        'metadata_verified': body.get('metadata_verified', body.get('metadataVerified')) is not False,
    }


def matching_rows(entries, playing, tracks):
    """Return strongest applicable matches; never invent a new occurrence.

    queueItem is emitted only when the native wrapper explicitly correlates its
    selected primary upload with the actual player or one of its counterparts.
    A bare native index, URL, playback token or expected stream proves no song.
    """
    actual = observation(playing)
    if not actual['video']:
        return []
    videos = {actual['video']}
    if (actual['counterparts'] and actual['playlist']
            and normalize_playlist_id(actual['counterpart_playlist'])
            == normalize_playlist_id(actual['playlist'])):
        videos.update(actual['counterparts'])
    exact = [item for item in entries if videos.intersection({
        item.get('video_id'), item.get('primary_video_id'), *item.get('youtube_ids', ())})]
    if exact:
        return exact
    recording = tracks.recording_for_source(actual['video'])
    if recording is not None:
        related = tracks.playback_context_recordings(recording)
        known = [item for item in entries if item.get('recording_id') in related]
        if known:
            return known
    # Title/artist fallback runs locally through RecordingMatcher (including
    # "Artist - Title" uploads) without mutating saved recordings.
    matcher = RecordingMatcher()
    if actual['metadata_verified'] and actual['title'] and actual['artist']:
        matches = matcher.match_context({
            'title': actual['title'],
            'artist': actual['artist'],
            'duration': actual['duration'],
            'album': actual['album'],
        }, entries)
        if matches:
            return matches
    if recording is None:
        return []
    detail_fn = getattr(tracks, 'recording_detail', None)
    detail = detail_fn(recording) if callable(detail_fn) else None
    if not isinstance(detail, dict):
        return []
    title, cat_title = normalize(actual['title']), normalize(detail.get('title'))
    if not cat_title or not artist_key(detail.get('artist')):
        return []
    # When verified player metadata explicitly names a different song title,
    # never override it with a catalog fallback.
    if actual['metadata_verified'] and title and title != cat_title:
        return []
    return matcher.match_context({
        'title': detail.get('title'),
        'artist': detail.get('artist'),
        'duration': detail.get('duration_s') or detail.get('duration'),
        'album': detail.get('album'),
    }, entries)


def _is_local_only_entry(entry):
    if entry.get('video_id') or entry.get('primary_video_id') or entry.get('youtube_ids'):
        return False
    return (entry.get('source') == 'local'
            or ('youtube_ids' in entry and not entry['youtube_ids'])
            or ('primary_video_id' in entry and entry['primary_video_id'] is None))


def matching_occurrence(entries, playing, tracks):
    matches = matching_rows(entries, playing, tracks)
    if len(matches) > 1:
        index = observation(playing)['index']
        if index is None:
            return None
        # YouTube Music's queue_item.index counts YouTube-projected entries
        # (omitting local-only files). For all-YouTube lists this equals enumerate().
        projected = 0
        resolved = []
        for item in entries:
            if _is_local_only_entry(item):
                continue
            if item in matches and projected == index:
                resolved.append(item)
            projected += 1
        matches = resolved
    return matches[0] if len(matches) == 1 else None


def actual_entry(entry, playing, tracks):
    """Preserve the queue's recording while exposing actual sounding identity."""
    video = observation(playing)['video']
    return {**entry, 'source': 'youtube', 'videoId': video,
            'actualRecordingId': tracks.recording_for_source(video)}


def matching_album(collection, body, tracks, *, browse_entries=None, browse_key=None):
    """Resolve a retained album candidate only through its current songs.

    Native autoplay can drop the original browse ID. The local album hint can
    survive that navigation, but has no authority over unrelated actual audio.
    """
    album_id = body.get('albumContext', body.get('album_context'))
    if type(album_id) is int and album_id > 0:
        match = matching_occurrence(collection.playback_context_entries(album_id=album_id), body, tracks)
        if match is not None:
            return match
    browse = body.get('albumBrowseId') or body.get('album_browse_id')
    if browse:
        entries = (browse_entries if browse_entries is not None and browse == browse_key
                   else collection.playback_context_entries(browse))
        return matching_occurrence(entries, body, tracks)


def validated_body(store, body, account):
    """Validate retained context before it can acquire listening attribution.

    A document's candidate survives autoplay and manual navigation. Membership,
    rather than that stale hint or a command acknowledgement, determines which
    existing playlist/album owns this actual song. Unknown native provider lists
    remain native context; an unknown retained app hint supplies no provenance.
    """
    actual, hint = body.get('playlist') or '', body.get('playlistContext') or ''
    selected, rejected = None, False
    for reference in dict.fromkeys(value for value in (hint, actual) if value):
        provider = normalize_playlist_id(reference)
        playlist = store.playlists.playback_context_playlist(account, provider)
        if playlist is None:
            if reference == actual and not reference.startswith('@'):
                selected = actual
                break
            rejected = True
            continue
        entries = store.playlists.playback_context_entries(playlist.id)
        if matching_rows(entries, body, store.tracks):
            selected = playlist.provider_playlist_id or playlist.playlist_scope_id
            break
        rejected = True
    result = {**body, 'playlist': selected}
    result.pop('playlistContext', None)
    if rejected and selected is None:
        result['generatedSelection'] = result['nativeRadioStart'] = False
    browse = body.get('albumBrowseId')
    album = matching_album(store.collection, body, store.tracks)
    result.pop('albumContext', None)
    if album is not None and album.get('album_browse_id'):
        result['albumBrowseId'] = album['album_browse_id']
        if (not hint and type(body.get('albumContext')) is int
                and body['albumContext'] == album['album_id']):
            # The actual native list remains in the raw player snapshot. Here
            # it must not replace the verified saved album's attribution after
            # native autoplay switches lists inside the same document.
            result['playlist'] = None
    elif browse:
        entries = store.collection.playback_context_entries(browse)
        if entries and not matching_rows(entries, body, store.tracks):
            result.pop('albumBrowseId', None)
    return result


def matches_videos(tracks, videos, body):
    """Match a detached album choice's saved source list without rewriting it."""
    entries = []
    for video in videos:
        recording = tracks.recording_for_source(video)
        detail = tracks.recording_detail(recording) if recording is not None else None
        entries.append({'id': video, 'video_id': video, 'recording_id': recording,
                        'title': (detail or {}).get('title'), 'artist': (detail or {}).get('artist')})
    return bool(matching_rows(entries, body, tracks))
