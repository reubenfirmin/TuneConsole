"""Relate actual audio to an existing queue without changing either identity.

YouTube may substitute another upload or performance. This is context matching,
not recording association: callers retain the observed source for Now Playing
and listening history, and the saved occurrence for queue position.
"""
from yt_playlist.util.matching import artist_key, normalize


def observation(body):
    """Use one shape for sensor frames and captured player snapshots."""
    item = body.get('queue_item') or body.get('queueItem') or {}
    return {
        'video': body.get('video_id') or body.get('videoId'),
        'playlist': body.get('playlist_ytm_id') or body.get('playlist') or '',
        'counterpart': item.get('video_id') or item.get('videoId'),
        'counterpart_playlist': item.get('playlist') or '', 'index': item.get('index'),
        'title': body.get('title'), 'artist': body.get('artist'),
        'metadata_verified': body.get('metadata_verified', body.get('metadataVerified')) is not False,
    }


def member_rows(members):
    """Keep the shared Music API's recording population and occurrence order."""
    return [{'id': member['occurrence_id'], 'recording_id': member['recording_id'],
             **member['metadata'],
             'youtube_ids': [source['video_id'] for source in member['sources'] if source.get('video_id')]}
            for member in members]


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
    if (actual['counterpart'] and actual['playlist']
            and actual['counterpart_playlist'].removeprefix('RDAMPL')
            == actual['playlist'].removeprefix('RDAMPL')):
        videos.add(actual['counterpart'])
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
    # Loose metadata establishes the same song only with both title and artist.
    # Existing normalization removes performance/mastering qualifiers; it does
    # not merge the actual recording with the saved one.
    title, artist = normalize(actual['title']), artist_key(actual['artist'])
    if not actual['metadata_verified'] or not title or not artist:
        return []
    return [item for item in entries if normalize(item.get('title')) == title
            and artist_key(item.get('artist')) == artist]


def matching_occurrence(entries, playing, tracks):
    matches = matching_rows(entries, playing, tracks)
    if len(matches) > 1:
        index = observation(playing)['index']
        matches = [item for position, item in enumerate(entries)
                   if item in matches and position == index]
    return matches[0] if len(matches) == 1 else None


def actual_entry(entry, playing, tracks):
    """Preserve the queue's recording while exposing actual sounding identity."""
    video = observation(playing)['video']
    return {**entry, 'source': 'youtube', 'videoId': video,
            'actualRecordingId': tracks.recording_for_source(video)}


def matching_album(collection, body, tracks):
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
        return matching_occurrence(collection.playback_context_entries(browse), body, tracks)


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
        provider = reference.removeprefix('RDAMPL').removeprefix('VL')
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
