"""Ordinary Radio checkpoint queue projection without provider receipts."""


def queue(state):
    return [(track, 'played' if position < state.get('position', -1) else
             'current' if position == state.get('position', -1) else 'queued')
            for position, track in enumerate(state.get('tracks', []))]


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
