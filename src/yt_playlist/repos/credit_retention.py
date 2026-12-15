"""Retire old artist captures while retaining exact delivery identities.

Heads and selections remain active. Retired deliveries retain their credit,
with no ownership of the metadata delivery or current selection.
"""
BATCH = 128
RETENTION_SECONDS = 30 * 86400
RETIRED_PURGE_SECONDS = 90 * 86400


def step(conn, now):
    """Retire one batch of expired captures and purge old retired captures, oldest first."""
    if not conn.in_transaction:
        raise RuntimeError('Artist capture retirement requires an outer transaction')
    if type(now) not in (int, float) or not -1.7976931348623157e308 <= now <= 1.7976931348623157e308:
        raise ValueError('Artist credit capture time must be finite')
    expired = conn.execute("""
        SELECT id FROM artist_credit_observations
        WHERE is_selected=0 AND is_capture_head=0 AND last_seen<?
        ORDER BY last_seen,id LIMIT ?
    """, (now - RETIRED_PURGE_SECONDS, BATCH)).fetchall()
    if expired:
        conn.executemany('DELETE FROM artist_credit_observations WHERE id=?', expired)
    rows = conn.execute("""
        SELECT id,delivery_key FROM artist_credit_observations
        WHERE retired=0 AND is_selected=0 AND is_capture_head=0
          AND capture_kind IN ('capture','provider_delivery') AND last_seen<?
        ORDER BY last_seen,id LIMIT ?
    """, (now - RETENTION_SECONDS, BATCH)).fetchall()
    for identity, delivery in rows:
        if delivery is None:
            conn.execute('DELETE FROM artist_credit_observations WHERE id=?', (identity,))
        else:
            conn.execute('UPDATE artist_credit_observations SET retired=1 WHERE id=?', (identity,))
    return bool(expired or rows)
