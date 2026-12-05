"""Retired mode identity summaries, without obsolete vectors or track lists."""
import json

BATCH = 128
CHECKPOINT = 'taste_mode_maintenance'
HIGH_WATER = 'taste_mode_high_water'
CREDIT_COLUMNS = (
    'credit_enabled INTEGER NOT NULL DEFAULT 0 CHECK(credit_enabled IN (0,1))',
    'credit_cursor INTEGER NOT NULL DEFAULT 0',
    'credit_completed INTEGER NOT NULL DEFAULT 0 CHECK(credit_completed IN (0,1))',
    'credit_next_scan_at REAL NOT NULL DEFAULT 0',
)


def step(conn, now, *, activate=False):
    if not conn.in_transaction:
        raise RuntimeError('Mode retirement requires an outer transaction')
    from yt_playlist.repos.artist_credit_storage import _clock
    _clock(now)
    row = conn.execute('SELECT value FROM settings WHERE key=?', (CHECKPOINT,)).fetchone()
    checkpoint = json.loads(row[0])
    if not activate and (not checkpoint['enabled'] or now < checkpoint['next_scan_at']):
        return False
    rows = conn.execute('SELECT legacy_mode_id FROM taste_groups WHERE legacy_mode_id>? AND mode_label IS NOT NULL '
                        'ORDER BY legacy_mode_id LIMIT ?',
                        (checkpoint['cursor'], BATCH)).fetchall()
    conn.executemany("UPDATE taste_groups SET mode_centroid=X'',mode_families='[]',mode_rep_keys='[]',"
                     "mode_payload_retired_at=coalesce(mode_payload_retired_at,?) WHERE legacy_mode_id=? AND mode_active=0 "
                     "AND (mode_payload_retired_at IS NULL OR length(mode_centroid)>0 OR mode_families<>'[]' OR mode_rep_keys<>'[]')",
                     [(now, identity) for (identity,) in rows])
    checkpoint.update(enabled=1, cursor=rows[-1][0] if rows else 0,
                      next_scan_at=0 if rows else now + 86400)
    conn.execute('UPDATE settings SET value=? WHERE key=?', (json.dumps(checkpoint), CHECKPOINT))
    return bool(rows)
