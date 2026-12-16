"""Dated confirmed rating changes on the existing player event stream."""


VIEW = 'confirmed_rating_actions'
KIND = 'confirmed_rating'


def append(conn, rows, *, playlist=None, capture_id=None):
    rows = tuple(rows)
    if not rows:
        return
    last = conn.execute('SELECT max(rating_action_id) FROM player_events WHERE rating_action_id IS NOT NULL').fetchone()[0]
    high_water = last or 0
    conn.executemany("""INSERT INTO player_events(account_id,kind,video_id,playlist_ytm_id,
        previous_rating_status,rating_status,rating_source,capture_id,at,rating_action_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        ((account, KIND, video, playlist, previous, status, source, capture_id, at, identity)
         for identity, (account, video, previous, status, source, at) in enumerate(rows, high_water + 1)))
