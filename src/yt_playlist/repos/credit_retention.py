"""Retire old artist captures while retaining exact delivery identities.

Heads and selections remain active. Retired deliveries retain their credit,
with no ownership of the metadata delivery or current selection.
"""
import json

BATCH = 128
RETENTION_SECONDS = 30 * 86400
CHECKPOINT = 'artist_credit_retention'


def state(conn):
    row = conn.execute('SELECT value FROM settings WHERE key=?', (CHECKPOINT,)).fetchone()
    return json.loads(row[0]) if row else {'enabled': 0, 'cursor': 0, 'completed': 0, 'next_scan_at': 0}


def step(conn, now, *, activate=False):
    """Inspect at most BATCH active captures and commit retirement with the cursor."""
    if not conn.in_transaction:
        raise RuntimeError('Artist capture retirement requires an outer transaction')
    if type(now) not in (int, float) or not -1.7976931348623157e308 <= now <= 1.7976931348623157e308:
        raise ValueError('Artist credit capture time must be finite')
    checkpoint = state(conn)
    if not checkpoint['enabled']:
        if not activate:
            return False
        checkpoint['enabled'] = 1
    if not activate and now < checkpoint['next_scan_at']:
        return False
    rows = conn.execute('SELECT o.* FROM artist_credit_observations o WHERE retired=0 AND o.id>? ORDER BY o.id LIMIT ?',
                        (checkpoint['cursor'], BATCH)).fetchall()
    for row in rows:
        # Unknown-time conversion duplicates have no independent runtime use.
        # Reconciliation and unknown-time fresh evidence remain conservative.
        obsolete = row['capture_kind'] in ('legacy_capture', 'selection_snapshot')
        expired = (row['capture_kind'] in ('capture', 'provider_delivery') and row['last_seen'] is not None
                   and row['last_seen'] < now - RETENTION_SECONDS)
        if obsolete or expired:
            if row['delivery_key'] is None:
                conn.execute('DELETE FROM artist_credit_observations WHERE id=? '
                             'AND is_capture_head=0 AND is_selected=0', (row['id'],))
            else:
                conn.execute('UPDATE artist_credit_observations SET retired=1 '
                             'WHERE id=? AND is_capture_head=0 AND is_selected=0', (row['id'],))
    if rows:
        checkpoint.update(cursor=rows[-1]['id'], next_scan_at=0)
    else:
        checkpoint.update(cursor=0, completed=1, next_scan_at=now + 86400)
    conn.execute('UPDATE settings SET value=? WHERE key=?', (json.dumps(checkpoint), CHECKPOINT))
    return bool(rows)
