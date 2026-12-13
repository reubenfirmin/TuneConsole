"""Current fitted estimates on recordings, independent of their selected Vibe fits."""

from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_COLUMNS as COLUMNS, ACOUSTICBRAINZ_VIBES as VIBES

PRESENT = '(' + ' OR '.join(column + ' IS NOT NULL' for column in COLUMNS) + ')'


def values(row):
    return {vibe: row[column] for vibe, column in zip(VIBES, COLUMNS) if row[column] is not None}


def score_rows(table='recordings'):
    return ' UNION ALL '.join(
        f"SELECT id AS recording_id,'{vibe}' AS vibe,{column} AS score FROM {table} WHERE {column} IS NOT NULL"
        for vibe, column in zip(VIBES, COLUMNS))


def put(conn, recording, vibe, score, *, existing=False):
    if vibe not in VIBES or not 0 <= score <= 1:
        raise ValueError('Invalid AcousticBrainz estimate')
    column = COLUMNS[VIBES.index(vibe)]
    clause = f' AND {column} IS NOT NULL' if existing else ''
    result = conn.execute(f'UPDATE recordings SET {column}=? WHERE id=?' + clause, (score, recording))
    if not existing and result.rowcount != 1:
        raise ValueError('AcousticBrainz estimate has no recording')
    return bool(result.rowcount)


def remove(conn, rows):
    grouped = {}
    for recording, vibe in rows:
        if vibe not in VIBES:
            raise ValueError('Invalid AcousticBrainz estimate')
        grouped.setdefault(vibe, []).append((recording,))
    for vibe, recordings in grouped.items():
        column = COLUMNS[VIBES.index(vibe)]
        conn.executemany(f'UPDATE recordings SET {column}=NULL WHERE id=? AND {column} IS NOT NULL', recordings)


def clear(conn, recordings):
    assignments = ','.join(column + '=NULL' for column in COLUMNS)
    conn.executemany(f'UPDATE recordings SET {assignments} WHERE id=? AND {PRESENT}',
                     ((recording,) for recording in dict.fromkeys(recordings)))
