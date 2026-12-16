"""Mood event membership. Callers own the transaction and Store lock."""
from yt_playlist.repos.catalog_keys import resolve_recording

PLAYER_EVENT = 'recommendation_sound'


def resolve_seed(conn, key):
    direct = conn.execute('SELECT id FROM recordings WHERE identity_key=?', (key,)).fetchone()
    candidates = [direct[0]] if direct else [row[0] for row in conn.execute(
        'SELECT recording_id FROM recording_aliases WHERE alias=?', (key,))]
    resolved = {resolve_recording(conn, recording_id) for recording_id in candidates}
    if len(resolved) == 1:
        return resolved.pop(), None
    return None, 'ambiguous_alias' if resolved else 'unknown_recording'


def _seed(position, recording, key, reason):
    return {'position': position, 'recording_id': recording,
            'unresolved_key': key if recording is None else None, 'reason': reason}


def _unique(seeds):
    by_identity = {}
    for seed in seeds:
        by_identity.setdefault((seed['recording_id'], seed['unresolved_key']), seed)
    return list(by_identity.values())


def store_seeds(conn, event, keys):
    seeds = []
    for position, key in enumerate(keys):
        if not isinstance(key, str):
            raise ValueError('Mood seed must be a recording lookup key')
        recording_id, reason = resolve_seed(conn, key)
        seeds.append(_seed(position, recording_id, key, reason))
    conn.executemany('INSERT INTO player_event_seeds(event_id,position,recording_id,unresolved_key,reason) '
                     'VALUES (?,?,?,?,?)',
                     ((event, seed['position'], seed['recording_id'], seed['unresolved_key'], seed['reason'])
                      for seed in _unique(seeds)))


def record(conn, keys, direction, now, *, cap=None, prune_before=None):
    event_id = conn.execute(
        'INSERT INTO player_events(kind,at,feedback_direction) VALUES (?,?,?)',
        (PLAYER_EVENT, now, int(direction)),
    ).lastrowid
    store_seeds(conn, event_id, keys)
    if prune_before is not None:
        conn.execute('DELETE FROM player_events WHERE kind=? AND at<?', (PLAYER_EVENT, prune_before))
    if cap is not None:
        conn.execute(
            'DELETE FROM player_events WHERE kind=? AND id NOT IN '
            '(SELECT id FROM player_events WHERE kind=? ORDER BY at DESC,id DESC LIMIT ?)',
            (PLAYER_EVENT, PLAYER_EVENT, cap),
        )
    return event_id


def recent(conn, limit):
    events = {}
    for event, created_at, direction, key in conn.execute('''WITH recent AS (
            SELECT id,at AS created_at,feedback_direction AS direction
            FROM player_events WHERE kind=? ORDER BY at DESC,id DESC LIMIT ?)
        SELECT e.id,e.created_at,e.direction,
               coalesce(target.identity_key,r.identity_key,s.unresolved_key)
        FROM recent e LEFT JOIN player_event_seeds s ON s.event_id=e.id
        LEFT JOIN recordings r ON r.id=s.recording_id
        LEFT JOIN recordings target ON target.id=r.redirect_recording_id
        ORDER BY e.created_at DESC,e.id DESC,s.position''', (PLAYER_EVENT, limit)):
        _, _, keys = events.setdefault(event, (created_at, direction, []))
        if key is not None:
            keys.append(key)
    return list(events.values())


def _replace(conn, field, previous, recording, key, reason):
    events = conn.execute(f'SELECT DISTINCT event_id FROM player_event_seeds WHERE {field}=?',
                          (previous,)).fetchall()
    for event, in events:
        seeds = [dict(row) for row in conn.execute(
            'SELECT position,recording_id,unresolved_key,reason FROM player_event_seeds '
            'WHERE event_id=? ORDER BY position', (event,))]
        changed = [_seed(seed['position'], recording, key, reason) if seed[field] == previous else seed
                   for seed in seeds]
        if changed != seeds:
            conn.execute('DELETE FROM player_event_seeds WHERE event_id=?', (event,))
            conn.executemany('INSERT INTO player_event_seeds VALUES (?,?,?,?,?)',
                ((event, seed['position'], seed['recording_id'], seed['unresolved_key'], seed['reason'])
                 for seed in _unique(changed)))


def resolve_key(conn, key, recording, reason):
    _replace(conn, 'unresolved_key', key, recording, key, reason)


def move_recording(conn, previous, recording):
    if previous != recording:
        _replace(conn, 'recording_id', previous, recording, None, None)


def resolve_pending(conn, key):
    recording_id, reason = resolve_seed(conn, key)
    resolve_key(conn, key, recording_id, reason)


def reassociate(conn, old_key, recording_id, *, previous_recording_id=None):
    # A pending key can still resolve to the previous owner until the catalog
    # publishes its redirect. Resolve it before moving that owner's membership.
    resolve_pending(conn, old_key)
    if previous_recording_id is not None:
        move_recording(conn, previous_recording_id, recording_id)
