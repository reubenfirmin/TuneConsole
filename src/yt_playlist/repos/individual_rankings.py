"""Each list owns its recordings. All edits use the caller's transaction."""
import math

from yt_playlist.core.recommendation_pools import RankingChange
from yt_playlist.core.sql import in_placeholders
from .state_document_files import PREPARATION

VIBE_POOL_CAP = 512
PPR_POOL_CAP = 100


def ensure(conn, surface, mode, lane):
    row = conn.execute('SELECT id FROM recommendation_pools WHERE surface=? AND mode_key=? AND pool_key=?',
                       (surface, mode, lane)).fetchone()
    if row:
        return row[0]
    kind = ('vibe' if surface.startswith('vibe:') else 'radio' if lane == 'membership'
            else lane if lane in ('ppr', 'fresh', 'temporal') else 'card')
    return conn.execute('''INSERT INTO recommendation_pools(surface,mode_key,pool_key,purpose,eligible_count)
        VALUES (?,?,?,?,0)''', (surface, mode, lane, kind)).lastrowid


def remove(conn, pool):
    conn.execute('DELETE FROM recommendation_candidates WHERE pool_id=?', (pool,))
    PREPARATION.clear(conn, f'unresolved:{pool}')
    conn.execute('DELETE FROM recommendation_pools WHERE id=?', (pool,))


def replace_group(conn, group, keys, now):
    retired = conn.execute("""SELECT id FROM recommendation_pools WHERE surface='radio' AND pool_key='ppr'
        AND NOT EXISTS (SELECT 1 FROM taste_groups WHERE external_key=mode_key AND name IS NOT NULL)""")
    for identity, in retired.fetchall():
        remove(conn, identity)
    if not group or not conn.execute('SELECT 1 FROM taste_groups WHERE external_key=? '
                                     'AND name IS NOT NULL', (group,)).fetchone():
        return
    pool = ensure(conn, 'radio', group, 'ppr')
    existing = [row[0] for row in conn.execute(
        'SELECT recording_id FROM recommendation_candidates WHERE pool_id=? ORDER BY order_key,recording_id',
        (pool,)).fetchall()]
    targets = []
    for key in list(keys)[:PPR_POOL_CAP]:
        row = conn.execute(
            'SELECT id FROM recordings WHERE identity_key=? AND redirect_recording_id IS NULL',
            (key,)).fetchone()
        if row is not None:
            targets.append(row[0])
    if existing == targets:
        return
    conn.execute('DELETE FROM recommendation_candidates WHERE pool_id=?', (pool,))
    conn.executemany('''INSERT INTO recommendation_candidates(pool_id,recording_id,order_key,evaluated_at)
        VALUES (?,?,?,?)''', ((pool, rid, rank, now) for rank, rid in enumerate(targets)))
    conn.execute('UPDATE recommendation_pools SET eligible_count=(SELECT count(*) FROM recommendation_candidates '
                 'WHERE pool_id=?) WHERE id=?', (pool, pool))


def current_ids(conn, ids):
    return {row[0] for row in conn.execute(f'''SELECT id FROM recordings
        WHERE id IN ({in_placeholders(ids)}) AND redirect_recording_id IS NULL''', tuple(ids))}


def revise(conn, surface, mode_key, purpose, changes, evaluated_at, current):
    if not conn.in_transaction or not math.isfinite(evaluated_at):
        raise ValueError('Ranking edits require a transaction and evaluation time')
    pool = ensure(conn, surface, mode_key, purpose)
    present = {row[0] for row in conn.execute(f'''SELECT recording_id FROM recommendation_candidates
        WHERE pool_id=? AND recording_id IN ({in_placeholders(changes)})''',
        (pool, *(change.recording_id for change in changes)))}
    rows = []
    for change in changes:
        if not isinstance(change, RankingChange) or type(change.recording_id) is not int:
            raise ValueError('Invalid recommendation update')
        if change.order_key is None or change.recording_id not in current:
            continue
        if (not math.isfinite(change.order_key) or change.score is not None and not math.isfinite(change.score)
                or change.intensity_band is not None and purpose != 'membership'):
            raise ValueError('Invalid recommendation placement')
        rows.append((pool, change.recording_id, change.order_key, change.score, change.reason,
                     change.lane, change.intensity_band, change.genre_key, evaluated_at))
    removed = present.difference(row[1] for row in rows)
    if removed:
        conn.execute(f'DELETE FROM recommendation_candidates WHERE pool_id=? AND recording_id IN ({in_placeholders(removed)})',
                     (pool, *removed))
    is_vibe = surface.startswith('vibe:')
    cutoff = None
    if is_vibe and rows:
        cutoff = conn.execute(
            'SELECT order_key, recording_id FROM recommendation_candidates '
            'WHERE pool_id=? ORDER BY order_key, recording_id LIMIT 1 OFFSET ?',
            (pool, VIBE_POOL_CAP - 1),
        ).fetchone()
        if cutoff is not None:
            cutoff_key = (cutoff[0], cutoff[1])
            rows = [row for row in rows if row[1] in present or (row[2], row[1]) <= cutoff_key]
    if rows:
        conn.executemany('''INSERT INTO recommendation_candidates
            (pool_id,recording_id,order_key,score,reason,lane,intensity_band,genre_key,evaluated_at)
            VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(pool_id,recording_id) DO UPDATE SET
            order_key=excluded.order_key,score=excluded.score,reason=excluded.reason,lane=excluded.lane,
            intensity_band=excluded.intensity_band,genre_key=excluded.genre_key,evaluated_at=excluded.evaluated_at
            WHERE recommendation_candidates.order_key IS NOT excluded.order_key
               OR recommendation_candidates.score IS NOT excluded.score
               OR recommendation_candidates.reason IS NOT excluded.reason
               OR recommendation_candidates.lane IS NOT excluded.lane
               OR recommendation_candidates.intensity_band IS NOT excluded.intensity_band
               OR recommendation_candidates.genre_key IS NOT excluded.genre_key''', rows)
    inserted = sum(1 for row in rows if row[1] not in present)
    if inserted != len(removed):
        conn.execute('UPDATE recommendation_pools SET eligible_count=eligible_count+? WHERE id=?',
                     (inserted - len(removed), pool))
    if is_vibe and inserted > 0 and (cutoff is not None or inserted > len(removed)):
        _trim_pool(conn, pool, VIBE_POOL_CAP)


def _trim_pool(conn, pool_id, cap):
    removed = conn.execute(
        'DELETE FROM recommendation_candidates WHERE pool_id=? AND rowid IN ('
        '  SELECT rowid FROM recommendation_candidates WHERE pool_id=? '
        '  ORDER BY order_key, recording_id LIMIT -1 OFFSET ?'
        ')',
        (pool_id, pool_id, cap),
    ).rowcount
    if removed:
        conn.execute(
            'UPDATE recommendation_pools SET eligible_count=(SELECT count(*) FROM recommendation_candidates '
            'WHERE pool_id=?) WHERE id=?',
            (pool_id, pool_id),
        )
    return removed


def prune_pools(conn, *, vibe_cap=VIBE_POOL_CAP, ppr_cap=PPR_POOL_CAP):
    """Remove orphaned PPR pools and trim oversized Vibe and PPR candidate pools."""
    if not conn.in_transaction:
        raise RuntimeError('Recommendation pool pruning requires an outer transaction')
    removed_pools = 0
    retired = conn.execute(
        "SELECT id FROM recommendation_pools WHERE surface='radio' AND pool_key='ppr' "
        'AND NOT EXISTS (SELECT 1 FROM taste_groups WHERE external_key=mode_key AND name IS NOT NULL)'
    ).fetchall()
    for pool_id, in retired:
        remove(conn, pool_id)
        removed_pools += 1
    trimmed_candidates = 0
    for pool_id, cap in (
        *((row[0], vibe_cap) for row in conn.execute(
            "SELECT id FROM recommendation_pools WHERE surface LIKE 'vibe:%' AND eligible_count>?", (vibe_cap,))),
        *((row[0], ppr_cap) for row in conn.execute(
            "SELECT id FROM recommendation_pools WHERE surface='radio' AND pool_key='ppr' AND eligible_count>?", (ppr_cap,))),
    ):
        trimmed_candidates += _trim_pool(conn, pool_id, cap)
    return removed_pools, trimmed_candidates
