"""Apply the former startup correction once to the retained weight, keeping its clock."""
from yt_playlist.core.rec_model_policy import reverted
from yt_playlist.repos import taste_axes, worker_settings


def _corrected(events, halflife_d):
    cap = 2.
    preceding, preceding_at, adjustment = 1., None, 0.
    for source, factor, recorded, at in events:
        if recorded >= cap or recorded <= 0. or factor <= 0.:
            adjustment = 0.
        else:
            before = recorded / factor
            if adjustment:
                # Derive actual decay from the log, including changes of half-life.
                if preceding == 1.:
                    retention = 0.
                    if abs(before - 1.) < 1e-12:
                        retention = reverted(2., preceding_at, at, halflife_d) - 1.
                else:
                    retention = (before - 1.) / (preceding - 1.)
                adjustment *= min(1., max(0., retention)) if -1e-12 <= retention <= 1. + 1e-12 else 0.
            if source != 'dislike':
                adjustment *= factor
            else:
                adjustment += before - recorded
            adjustment = min(cap - recorded, max(0., adjustment))
        preceding, preceding_at = recorded, at
    return preceding + adjustment


def correct_weights(conn):
    try:
        days = min(365, max(7, round(float(worker_settings.read(conn, 'rec_param:weight_revert_halflife_d', '60')))))
    except (ValueError, OverflowError):
        days = 60
    rows = conn.execute(f"""
        WITH events AS MATERIALIZED (SELECT * FROM {taste_axes.GRADUATIONS}), first_dislikes AS (
            SELECT axis_id, min(id) AS first_id FROM events WHERE source='dislike' GROUP BY axis_id
        ), recorded_weights AS (
            SELECT w.id axis_id, d.first_id, max(e.id) AS last_id
            FROM first_dislikes d JOIN taste_axes w ON w.id=d.axis_id
            JOIN events e ON e.axis_id=w.id
                AND e.id>=d.first_id AND e.created_at=w.weight_updated_at AND e.new_weight=w.weight
            WHERE w.weight<>0 AND e.source<>'dated-support'
            GROUP BY w.id
        )
        SELECT w.axis_id, e.source, e.factor, e.new_weight, e.created_at
        FROM recorded_weights w JOIN events e ON e.axis_id=w.axis_id
        WHERE e.id BETWEEN w.first_id AND w.last_id AND e.source<>'dated-support'
        ORDER BY e.id
    """)
    history = {}
    for axis_id, source, factor, new_weight, at in rows:
        history.setdefault(axis_id, []).append((source, factor, new_weight, at))
    conn.executemany('UPDATE taste_axes SET weight=? WHERE id=?',
                     ((_corrected(events, days), identity) for identity, events in history.items()))
