"""Frozen catalog rows for migration fixtures predating current repositories."""


def seed_entry(conn, video, title, artist, *, library=True, duration_s=None, available=None):
    with conn.atomic():
        key = f'{title.lower()}|{artist.lower()}'
        if conn.execute('SELECT 1 FROM recordings WHERE identity_key=?', (key,)).fetchone():
            key = f'@fixture:{video}|{artist.lower()}'
        recording = conn.execute(
            'INSERT INTO recordings(identity_key,title,artist,effective_title,effective_artist,created_at) '
            'VALUES (?,?,?,?,?,1)', (key, title, artist, title, artist)).lastrowid
        return conn.execute(
            'INSERT INTO track_sources(recording_id,video_id,title,artist,source_type,library_origin,library_added_at,'
            'duration_s,available) VALUES (?,?,?,?,\'youtube\',?,?,?,?)',
            (recording, video, title, artist, 'test' if library else None, 1. if library else None,
             duration_s, available)).lastrowid
