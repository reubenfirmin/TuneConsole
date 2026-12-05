"""Choose surviving artist state without changing its captured predecessors."""
def latest(rows, timestamp, target):
    if not rows:
        return None
    def order(row):
        return (row[timestamp] if row[timestamp] is not None else float('-inf'),
                row['artist_id'] == target)
    winner = dict(max(rows, key=order))
    winner['artist_id'] = target
    return winner


def candidate(rows, target):
    winner = latest(rows, 'found_at', target)
    if winner is None:
        return None
    winner['found_at'] = min((row['found_at'] for row in rows if row['found_at'] is not None), default=None)
    winner.update(recovery_filename=None, recovery_digest=None, recovery_bytes=None)
    return winner


def origins_after_artist_move(origins, previous, target):
    result = []
    for item in origins:
        artists = {}
        for source in item['artists']:
            row = dict(source)
            if row['artist_id'] == previous:
                row['artist_id'] = target
            existing = artists.get(row['artist_id'])
            if existing is None or row['score'] > existing['score']:
                artists[row['artist_id']] = row
        result.append({**item, 'artists': list(artists.values())})
    return result
