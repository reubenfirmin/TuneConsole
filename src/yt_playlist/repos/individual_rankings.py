"""Each list owns its recordings. All edits use the caller's transaction."""
import math

from yt_playlist.core.recommendation_pools import RankingChange
from yt_playlist.core.sql import in_placeholders
from .state_document_files import PREPARATION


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
    conn.execute('DELETE FROM recommendation_candidates WHERE pool_id=?', (pool,))
    conn.executemany('''INSERT INTO recommendation_candidates(pool_id,recording_id,order_key,evaluated_at)
        SELECT ?,id,?,? FROM recordings WHERE identity_key=? AND redirect_recording_id IS NULL''',
        ((pool, rank, now, key) for rank, key in enumerate(keys)))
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
    if rows:
        conn.executemany('''INSERT INTO recommendation_candidates
            (pool_id,recording_id,order_key,score,reason,lane,intensity_band,genre_key,evaluated_at)
            VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(pool_id,recording_id) DO UPDATE SET
            order_key=excluded.order_key,score=excluded.score,reason=excluded.reason,lane=excluded.lane,
            intensity_band=excluded.intensity_band,genre_key=excluded.genre_key,evaluated_at=excluded.evaluated_at''', rows)
    if len(rows) != len(present):
        conn.execute('UPDATE recommendation_pools SET eligible_count=eligible_count+? WHERE id=?',
                     (len(rows) - len(present), pool))
