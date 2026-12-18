"""Ordinary Radio checkpoint queue projection without provider receipts."""


def queue(state, started):
    """Passing a saved position is not evidence of playback."""
    current = state.get('position', -1)
    return [(track, 'current' if i == current else 'queued' if i > current else
             'played' if i in started else 'pending')
            for i, track in enumerate(state.get('tracks', []))]


def project_queue(state, header, rows):
    state.update(identity=header['account_id'], episode_id=header['id'], phase=header['status'])
    tracks = []
    for row in rows:
        track = dict(state['tracks'][row['position']])
        track['recording_id'] = row['recording_id']
        for field in ('key', 'identity_key'):
            if field in track:
                track[field] = row['identity_key']
        tracks.append(track)
    state['tracks'] = tracks
