"""Bounded recommendation staging, atomic head switch and in-process build tracking."""
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, astuple, fields
import sqlite3
import threading

from yt_playlist.repos import recommendation_chunks, recommendation_pool_membership
from yt_playlist.core.activity import WorkBudgetExceeded, check_cancellable_work
from yt_playlist.core.db_checkpoint import checkpoint_wal, deferred_autocheckpoint
from yt_playlist.core.db_diagnostics import database_operation
from yt_playlist.core.db_writes import reserved_write
from yt_playlist.repos.recommendation_custody import retain, release
from yt_playlist.core.recommendation_plan import (
    BATCH_ROWS, Build, Framing, MAX_PLAN_BYTES, MAX_SLOTS, OUTPUT_BATCH_ROWS, Output, Plan,
    SLOT_BATCH_ROWS, Slot, finite as _finite, validate,
)
from yt_playlist.core.sql import in_placeholders

CLEANUP_ROWS = 1024
CLEANUP_POOLS = 32
FRAMING_COLUMNS = ','.join(field.name for field in fields(Framing))


def _active_registry(store):
    owner = getattr(store, '_evidence_source', store)
    registry = getattr(owner, '_active_recommendation_builds', None)
    if registry is None:
        registry = (threading.Lock(), {})
        owner._active_recommendation_builds = registry
    return registry


def register_build(store, generation_id):
    lock, active = _active_registry(store)
    with lock:
        active.setdefault(generation_id, set())


def unregister_build(store, generation_id):
    lock, active = _active_registry(store)
    with lock:
        active.pop(generation_id, None)


def register_pool(store, generation_id, pool_id):
    lock, active = _active_registry(store)
    with lock:
        active.setdefault(generation_id, set()).add(pool_id)


def unregister_pool(store, generation_id, pool_id):
    lock, active = _active_registry(store)
    with lock:
        pools = active.get(generation_id)
        if pools is not None:
            pools.discard(pool_id)


def active_generations(store):
    if store is None:
        return ()
    lock, active = _active_registry(store)
    with lock:
        return tuple(active)


def active_pools(store):
    if store is None:
        return ()
    lock, active = _active_registry(store)
    with lock:
        return tuple({pool_id for pools in active.values() for pool_id in pools})


@contextmanager
def staging_write(repo):
    committed, deferred = False, False
    try:
        with database_operation('RecProposalsRepo.stage'), repo._lock:
            check_cancellable_work()
            if repo.conn.in_transaction:
                raise RuntimeError('Recommendation staging requires an idle serving connection')
            with deferred_autocheckpoint(repo.conn, repo._store._db_path is not None) as deferred:
                with repo.conn:
                    repo.conn.execute('BEGIN IMMEDIATE')
                    yield repo.conn
                committed = True
    finally:
        if deferred and committed:
            checkpoint_wal(repo._store._db_path)


def start_build(repo, plan, digest):
    generation = None
    try:
        with staging_write(repo) as conn:
            generation = conn.execute(
                'INSERT INTO recommendation_generations(external_key,'
                'output_digest,bundle_required,input_revision,revision_reason,created_at) '
                'VALUES (?,?,?,?,?,?) RETURNING id',
                (plan.external_key, digest, int(plan.framing is not None), plan.input_revision,
                 'legacy_not_recorded' if plan.input_revision is None else None,
                 plan.created_at),
            ).fetchone()[0]
            counts = Counter(slot.surface for slot in plan.slots)
            files = Counter(output.surface for output in plan.outputs)
            conn.executemany(
                'INSERT INTO recommendation_generation_surfaces(generation_id,surface,pool_count,output_count) '
                'VALUES (?,?,?,?)',
                [(generation, surface, counts[surface], files[surface])
                 for surface in sorted(counts.keys() | files.keys())],
            )
            register_build(repo._store, generation)
        return Build(generation, digest)
    except BaseException:
        if generation is not None:
            unregister_build(repo._store, generation)
        raise


def release_build(repo, build):
    unregister_build(repo._store, build.generation_id)


def _create_pool(conn, prepared):
    return conn.execute(
        'INSERT INTO recommendation_pools(pool_key,'
        'input_fingerprint,content_digest,purpose,eligible_count) VALUES (?,?,?,?,?) RETURNING id',
        (prepared.pool_key, prepared.input_fingerprint,
         prepared.content_digest, prepared.purpose, len(prepared.candidates)),
    ).fetchone()[0]


def begin_pool(repo, build, prepared):
    identity = None
    try:
        with staging_write(repo) as conn:
            row = conn.execute(
                'SELECT id FROM recommendation_pools '
                'WHERE content_digest=? AND complete=1 AND retiring=0',
                (prepared.content_digest,),
            ).fetchone()
            if row is not None:
                identity = row[0]
                register_pool(repo._store, build.generation_id, identity)
                return identity, True, None
            identity = _create_pool(conn, prepared)
            register_pool(repo._store, build.generation_id, identity)
            recommendation_pool_membership.append(conn, identity, prepared.candidates[:BATCH_ROWS], 0)
            count = min(BATCH_ROWS, len(prepared.candidates))
            return identity, False, count
    except BaseException:
        if identity is not None:
            unregister_pool(repo._store, build.generation_id, identity)
        raise


def attach_pool(repo, build, slot, identity, content_digest):
    with staging_write(repo) as conn:
        attached = identity
        try:
            conn.execute('UPDATE recommendation_pools SET complete=1 WHERE id=? AND complete=0', (identity,))
        except sqlite3.IntegrityError:
            sealed = conn.execute(
                'SELECT id FROM recommendation_pools '
                'WHERE content_digest=? AND complete=1 AND retiring=0',
                (content_digest,),
            ).fetchone()
            if sealed is None:
                raise
            attached = sealed[0]
        conn.execute(
            'INSERT INTO recommendation_surface_pools '
            '(generation_id,surface,mode_key,purpose,pool_id) VALUES (?,?,?,?,?)',
            (build.generation_id, slot.surface, slot.mode_key, slot.purpose, attached),
        )
    unregister_pool(repo._store, build.generation_id, identity)
    return attached


def _output(conn, plan, generation, output, filename, file_identity):
    pool_id = None
    if output.pool_digest is not None:
        row = conn.execute(
            'SELECT m.pool_id FROM recommendation_surface_pools m '
            'JOIN recommendation_pools p ON p.id=m.pool_id '
            'WHERE m.generation_id=? AND m.surface=? AND p.content_digest=? LIMIT 1',
            (generation, output.surface, output.pool_digest),
        ).fetchone()
        pool_id = row[0] if row is not None else None
    recommendation_chunks.attach(conn, file_identity, generation, filename, plan.created_at, output.expires_at,
                                 pool_id, output.first_rank, output.last_rank)


def finish(conn, plan, build, at):
    """Write framing and switch the committed recommendation head in one atomic SQL write."""
    if not conn.in_transaction or not _finite(at):
        raise RuntimeError('Recommendation publication requires an outer transaction and finite time')
    if plan is not None and plan.framing is not None:
        values = astuple(plan.framing)
        marks = in_placeholders(values)
        updated = conn.execute(
            f"UPDATE recommendation_generations SET status='published',published_at=?,"
            f'({FRAMING_COLUMNS})=({marks}) '
            "WHERE id=? AND status='building' AND output_digest=?",
            (at, *values, build.generation_id, build.plan_digest),
        ).rowcount
    else:
        updated = conn.execute(
            "UPDATE recommendation_generations SET status='published',published_at=? "
            "WHERE id=? AND status='building' AND output_digest=?",
            (at, build.generation_id, build.plan_digest),
        ).rowcount
    if not updated:
        raise WorkBudgetExceeded('Recommendation generation is not ready to publish')
    conn.execute(
        'UPDATE recommendation_generation_surfaces SET selected=0 WHERE selected=1 AND surface IN '
        '(SELECT surface FROM recommendation_generation_surfaces WHERE generation_id=?)',
        (build.generation_id,),
    )
    conn.execute('UPDATE recommendation_generation_surfaces SET selected=1 WHERE generation_id=?',
                 (build.generation_id,))


@dataclass(frozen=True)
class Retirement:
    rows: int = 0
    generations: int = 0
    pools: int = 0

    def __bool__(self):
        return bool(self.rows or self.generations or self.pools)


def _delete(conn, table, columns, predicate, parameters, limit):
    keys = ','.join(columns)
    return conn.execute(
        f'DELETE FROM {table} WHERE ({keys}) IN (SELECT {keys} FROM {table} WHERE '
        + predicate + ' LIMIT ?)', (*parameters, limit),
    ).rowcount


def cleanup(repo):
    """Give generations and orphan pools independent bounded progress."""
    generations = cleanup_generations(repo)
    pools = cleanup_pools(repo)
    return bool(generations or pools)


def _retiring_generation(conn, active=()):
    from yt_playlist.repos.recommendation_custody import HOME_GENERATIONS

    exclude = f' AND g.id NOT IN ({in_placeholders(active)})' if active else ''
    return conn.execute(
        'SELECT g.id,g.status FROM recommendation_generations g WHERE NOT EXISTS('
        'SELECT 1 FROM recommendation_generation_surfaces s WHERE s.generation_id=g.id AND s.selected=1) '
        f"AND g.evidence_roots='[]' AND g.id NOT IN ({HOME_GENERATIONS}){exclude} "
        'ORDER BY g.id LIMIT 1',
        active,
    ).fetchone()


def _orphan_pools(active=()):
    exclude = f' AND p.id NOT IN ({in_placeholders(active)})' if active else ''
    return (
        'SELECT p.id FROM recommendation_pools p WHERE NOT EXISTS('
        'SELECT 1 FROM recommendation_surface_pools m WHERE m.pool_id=p.id) AND NOT EXISTS('
        f'SELECT 1 FROM {recommendation_chunks.VIEW} o WHERE o.pool_id=p.id){exclude} '
        'ORDER BY p.id LIMIT ?'
    )


def retirement_pending(conn, *, store=None):
    """Use the collectors' actual owners, including abandoned builds and orphan pools."""
    live_gens = active_generations(store)
    live_pools = active_pools(store)
    return bool(
        _retiring_generation(conn, live_gens)
        or conn.execute(_orphan_pools(live_pools), (*live_pools, 1)).fetchone()
    )


@contextmanager
def _retirement_write(repo, checkpoint):
    """Reserve outside the connection lock and commit one short prefix."""
    committed = deferred = False
    try:
        with reserved_write(repo._store):
            with deferred_autocheckpoint(repo.conn, repo._store._db_path is not None) as deferred:
                yield repo.conn
                repo.conn.commit()
                committed = True
    finally:
        if checkpoint and deferred and committed:
            repo.checkpoint_retirement()


def cleanup_generations(repo, *, checkpoint=True, row_limit=CLEANUP_ROWS):
    """Fence a no-longer-required generation, then remove a bounded prefix."""
    with _retirement_write(repo, checkpoint) as conn:
        row = _retiring_generation(conn, active_generations(repo._store))
        if row:
            identity, status = row
            if status != 'retiring':
                conn.execute("UPDATE recommendation_generations SET status='retiring' WHERE id=?", (identity,))
            removed = recommendation_chunks.detach(conn, identity, row_limit)
            for table, columns in (('recommendation_surface_pools', ('generation_id', 'surface', 'mode_key', 'purpose')),
                                   ('recommendation_generation_surfaces', ('generation_id', 'surface'))):
                if removed == row_limit:
                    return Retirement(rows=removed)
                removed += _delete(conn, table, columns, 'generation_id=?', (identity,), row_limit - removed)
            if removed == row_limit:
                return Retirement(rows=removed)
            conn.execute('DELETE FROM recommendation_generations WHERE id=?', (identity,))
            return Retirement(rows=removed, generations=1)
        return Retirement()


def cleanup_pools(repo, *, checkpoint=True, row_limit=CLEANUP_ROWS, pool_limit=CLEANUP_POOLS):
    """Drain orphan pools even while generations remain eligible for retirement."""
    removed = retired = 0
    with _retirement_write(repo, checkpoint) as conn:
        live = active_pools(repo._store)
        selected = tuple(row[0] for row in conn.execute(_orphan_pools(live), (*live, pool_limit)))
        if not selected:
            return Retirement()
        marks = in_placeholders(selected)
        conn.execute('UPDATE recommendation_pools SET retiring=1 WHERE retiring=0 AND id IN (' + marks + ')', selected)
        check_cancellable_work()
        removed = _delete(conn, 'recommendation_candidates', ('pool_id', 'rank'),
                          'pool_id IN (' + marks + ')', selected, row_limit)
        empty = tuple(row[0] for row in conn.execute(
            'SELECT p.id FROM recommendation_pools p WHERE p.id IN (' + marks + ') AND '
            'NOT EXISTS(SELECT 1 FROM recommendation_candidates c WHERE c.pool_id=p.id)', selected))
        if empty:
            marks = in_placeholders(empty)
            retired = conn.execute('DELETE FROM recommendation_pools WHERE id IN (' + marks + ')', empty).rowcount
    return Retirement(rows=removed, pools=retired)
