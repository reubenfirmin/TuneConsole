"""SQL queries and mutations for item ratings and recording rating statuses."""
from yt_playlist.core.sql import chunked, in_placeholders
from yt_playlist.repos import rating_actions, rating_observations
from yt_playlist.repos.rating_queries import rating_cte


def item_rating_inputs(conn, account_id, video_ids):
    previous, unbanned = {}, {}
    video_ids = list(dict.fromkeys(video_ids))
    for batch in chunked(video_ids):
        slots = in_placeholders(batch)
        previous.update((row['video_id'], dict(row)) for row in conn.execute(
            f'SELECT video_id,status,source,observed_at FROM item_ratings '
            f'WHERE account_id=? AND video_id IN ({slots})', (account_id, *batch)))
        for row in conn.execute(
                'SELECT y.video_id,f.created_at FROM rec_feedback f JOIN track_sources y '
                'ON y.recording_id=f.recording_id '
                f"WHERE y.video_id IN ({slots}) AND f.surface='rating_override' AND f.kind='unban'", batch):
            unbanned.setdefault(row['video_id'], row['created_at'])
    return previous, unbanned


def write_item_ratings(conn, observations, action_rows, *, playlist=None, capture_id=None):
    with conn.atomic(join=True):
        rating_actions.append(conn, action_rows, playlist=playlist, capture_id=capture_id)
        conn.executemany(
            'INSERT INTO item_ratings(account_id,video_id,status,source,observed_at) VALUES (?,?,?,?,?) '
            'ON CONFLICT(account_id,video_id) DO UPDATE SET '
            'source=excluded.source,observed_at=excluded.observed_at,status=excluded.status',
            observations)


def recording_rating_statuses(conn, recording_id, account_id):
    return dict(conn.execute('''
        WITH target_recordings(id) AS (
            SELECT id FROM recordings WHERE id=? AND redirect_recording_id IS NULL
            UNION ALL
            SELECT id FROM recordings WHERE redirect_recording_id=?
        )
        SELECT ir.video_id,ir.status FROM target_recordings r
        JOIN track_sources s ON s.recording_id=r.id
        JOIN item_ratings ir ON ir.video_id=s.video_id
        WHERE ir.account_id=? AND ir.status IN ('LIKE','DISLIKE')
        ORDER BY s.id
    ''', (recording_id, recording_id, account_id)))


def recording_rating_status(conn, recording_id):
    row = conn.execute(f'WITH requested_recordings(recording_id) AS (VALUES (?)), '
                       f'{rating_cte(selected=True)} SELECT status FROM recording_ratings',
                       (recording_id,)).fetchone()
    return row['status'] if row else 'INDIFFERENT'


def recording_rating_time(conn, recording_id):
    row = conn.execute('''
        WITH target_recordings(id) AS (
            SELECT id FROM recordings WHERE id=? AND redirect_recording_id IS NULL
            UNION ALL
            SELECT id FROM recordings WHERE redirect_recording_id=?
        )
        SELECT MAX(observed_at) FROM (
            SELECT ir.observed_at FROM target_recordings r
            JOIN item_ratings ir ON ir.recording_id=r.id
            UNION ALL
            SELECT ir.observed_at FROM target_recordings r
            JOIN track_sources s ON s.recording_id=r.id
            JOIN item_ratings ir ON ir.video_id=s.video_id AND ir.recording_id IS NULL
        )
    ''', (recording_id, recording_id)).fetchone()
    return row[0] or 0


def recording_device_rating(conn, recording_id):
    row = rating_observations._device_rating(conn, recording_id)
    return dict(row) if row is not None else None


def retained_rating_statuses(conn, account_id, video_ids, *, newer_than=None):
    """Read winning exact-source ratings, including actions absent from an older snapshot."""
    video_ids = list(video_ids)
    retained = {}
    for batch in chunked(video_ids):
        retained.update(conn.execute('SELECT video_id,status FROM item_ratings '
            'WHERE account_id=? AND video_id IN (' + in_placeholders(batch) + ')',
            (account_id, *batch)))
    if newer_than is not None:
        retained.update(conn.execute('SELECT video_id,status FROM item_ratings '
            'WHERE account_id=? AND observed_at>=?', (account_id, newer_than)))
    return retained


def item_rating(conn, account_id, video_id):
    row = conn.execute(
        "SELECT status,source,observed_at FROM item_ratings WHERE account_id=? AND video_id=?",
        (account_id, video_id)).fetchone()
    return dict(row) if row else None


def rating_rows(conn, keys):
    return rating_observations.rating_rows(conn, keys)


def action_rating_rows(conn, account_id):
    return [dict(row) for row in conn.execute(
        "SELECT ir.video_id,ir.status,ir.observed_at,r.identity_key FROM item_ratings ir "
        "LEFT JOIN track_sources y ON y.video_id=ir.video_id "
        "LEFT JOIN recordings r ON r.id=y.recording_id "
        "WHERE ir.account_id=? AND ir.source IN ('api','action') "
        "ORDER BY ir.observed_at,ir.video_id", (account_id,))]


def rating_feedback_rows(conn, keys):
    return rating_observations.feedback_rows(conn, keys)


def has_youtube_rating(conn, video_id):
    return rating_observations.has_youtube_rating(conn, video_id)
