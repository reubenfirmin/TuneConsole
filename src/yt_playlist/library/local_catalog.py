"""Build the local presentation cache from registered files and shared recording metadata."""
from uuid import NAMESPACE_URL, uuid5

from yt_playlist.core.local_source_policy import artwork_url, display_metadata, local_recordings, source_available
from yt_playlist.util.navigation import album_url, artist_url, track_url


def entity_id(kind, key):
    return 'local-' + uuid5(NAMESPACE_URL, f'tuneconsole:local-{kind}:{key}').hex


def _recording_entries(entries):
    recordings = {}
    for entry in entries:
        reference = entry['recordingReference']
        previous = recordings.get(reference)
        if previous is None or (entry['available'] and not previous['available']):
            recordings[reference] = entry
    return list(recordings.values())


def build(snapshot, *, previous=None, catalog=None, shared=None):
    """Cache file presentation, rebuilding only changed sources and their groups.

    The database remains authoritative. This cache avoids rebuilding every file
    and artist when one file's tags or recording evidence changes.
    """
    if shared is None:
        shared = {}
    before = ({identity: (row, origin, match) for identity, row, origin, match in local_recordings(previous)}
              if previous is not None else {})
    tracks = dict(catalog['tracks']) if catalog else {}
    changed = set(tracks)
    active = set()
    for media_id, row, origin, match in local_recordings(snapshot):
        active.add(media_id)
        if (before.get(media_id) == (row, origin, match)
                and (catalog or {}).get('shared', {}).get(media_id) == shared.get(media_id)
                and previous['folders'][row['root']] == snapshot['folders'][row['root']]):
            changed.discard(media_id)
            continue
        changed.add(media_id)
        reference = match['recording_id'] if match else origin
        display = {**display_metadata(row), **shared.get(media_id, {}), **row.get('metadata', {})}
        recording = display.pop('recording_id', None)
        artist, album = display['artist'], display['album']
        entry = {'source': 'local', 'localId': media_id, 'mediaUrl': f'/local-audio/{media_id}', 'href': track_url(media_id),
                 **display, 'thumbnail': artwork_url(media_id, row) or display.get('thumbnail', ''),
                 'recordingReference': reference,
                 'recordingId': recording,
                 'available': source_available(row, snapshot['folders'][row['root']]),
                 'duration': row.get('duration', 0)}
        if artist:
            artist_id = entity_id('artist', artist.casefold())
            entry['artistHref'] = artist_url(artist_id)
        if album:
            album_id = entity_id('album', (artist.casefold(), album.casefold()))
            entry['albumHref'] = album_url(album_id)
        tracks[media_id] = {**entry, 'entry': entry, 'identification': match, 'originalReference': origin,
                           '_artist_id': artist_id if artist else None}
    for identity in tracks.keys() - active:
        changed.add(identity)
        tracks.pop(identity)
    affected = [source for identity in changed for source in
                (tracks.get(identity), (catalog or {}).get('tracks', {}).get(identity)) if source]
    artist_ids = {source['_artist_id'] for source in affected} - {None}
    references = {source[field] for source in affected for field in ('recordingReference', 'originalReference')}
    artists = {key: group for key, group in (catalog or {}).get('artists', {}).items() if key not in artist_ids}
    copies = {key: identities for key, identities in (catalog or {}).get('copies', {}).items() if key not in references}
    recording_counts = {}
    for source in tracks.values():
        entry, artist_id = source['entry'], source['_artist_id']
        recording_id = source.get('recordingId')
        if recording_id is not None:
            recording_counts[recording_id] = recording_counts.get(recording_id, 0) + 1
        if artist_id in artist_ids:
            artists.setdefault(artist_id, {'id': artist_id, 'artist': source['artist'], 'entries': []})[
                'entries'].append(entry)
        for reference in {source['recordingReference'], source['originalReference']} & references:
            copies.setdefault(reference, []).append(source['localId'])
    for identity in artist_ids & artists.keys():
        group = artists[identity]
        group['entries'] = _recording_entries(group['entries'])
    return {'tracks': tracks, 'artists': artists, 'copies': copies, 'shared': shared,
            'recording_counts': recording_counts,
            'entries': _recording_entries(track['entry'] for track in tracks.values() if track['available'])}
