"""Resolve audio storage after a recording has been selected.

Local files and YouTube sources are sources of ordinary recordings. Storage must
not change recommendation rank, allocate special slots, split a collection, or
choose a different page or set of track actions. File management belongs on the
Local Tracks screen. These helpers only prepare playback; they select no music.
"""
from yt_playlist.util.navigation import track_url


def playlist_sources(member, source='all'):
    """Apply listener overrides, then On Air's YouTube-first playback policy.

    On Air has already selected the recording. An automatically saved source
    ID or playback_preferred flag is not a listener's choice of local audio.
    Try every usable YouTube copy before falling back to this recording's file.
    Ordinary playlists retain their existing source order and explicit choices.
    """
    sources = member['sources']
    pin = member['source_pin_id']
    if pin is not None:
        sources = [row for row in sources if row['id'] == pin]
    if source == 'all' and member['playback_source_policy'] in ('local', 'youtube'):
        source = member['playback_source_policy']
    if source != 'all':
        sources = [row for row in sources if row['source_type'] == source]
    if member.get('on_air'):
        sources = sorted(sources, key=lambda row: row['source_type'] != 'youtube')
    return sources


def entry(music, row):
    """Prepare one source, retaining the selected recording's display metadata."""
    if media_id := row.get('local_id'):
        source = music.catalog['tracks'].get(media_id)
        if not source or not source['available']:
            return None
        if hasattr(music, 'available_source'):
            current = music.available_source(media_id, source['recordingReference'])
            if current is None:
                return None
            result = dict(current)
        else:
            result = dict(source['entry'])
    elif video := row.get('video_id'):
        result = {'source': 'youtube', 'videoId': video, 'href': track_url(video)}
    else:
        return None
    result.update({field: row[field] for field in ('title', 'artist', 'album', 'thumbnail')
                   if row.get(field) not in (None, '')})
    if row.get('recording_id') is not None:
        result['recordingId'] = row['recording_id']
        result['href'] = track_url(row)
    if row.get('duration_s') is not None:
        result['duration'] = row['duration_s']
    return result
