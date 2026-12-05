"""Replay the live group and policy cutover on a private Library snapshot."""
import hashlib
import sqlite3
from time import perf_counter

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.core import bundle_plan, recommendation_plan, recommendation_pools
from yt_playlist.core.migrations import recommendation_policy_retirement, retire_policy_archive_indexes
from yt_playlist.core.store import Store


def _served_fact_digest(conn):
    columns = ','.join(recommendation_policy_retirement.IMPRESSION_COLUMNS)
    digest = hashlib.sha256()
    for row in conn.execute(f'SELECT {columns} FROM rec_served_impressions ORDER BY id'):
        digest.update(repr(row).encode())
    return digest.digest()


def test_actual_library_policy_retirement_preserves_served_facts():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed Library snapshot')
    with sqlite3.connect(path) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        before = conn.execute('SELECT count(*),min(id),max(id) FROM rec_served_impressions').fetchone()
        served_facts = _served_fact_digest(conn)
        generation_count = conn.execute('SELECT count(*) FROM recommendation_generations').fetchone()[0]
        pool_count = conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0]
        history = conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall()
        archived_indexes = conn.execute("SELECT name FROM sqlite_schema WHERE type='index' "
                                        "AND sql LIKE '%recommendation_policy_archive:%'").fetchall()
    started = perf_counter()
    store = Store(path)
    try:
        store.init_schema()
    finally:
        store.conn.close()
    with sqlite3.connect(path) as conn:
        recommendation_policy_retirement.validate(conn)
        retire_policy_archive_indexes.validate(conn)
        assert conn.execute('SELECT * FROM schema_changes ORDER BY version LIMIT ?', (len(history),)).fetchall() == history
        assert conn.execute('SELECT count(*),min(id),max(id) FROM rec_served_impressions').fetchone() == before
        assert _served_fact_digest(conn) == served_facts
        assert conn.execute('SELECT count(*) FROM recommendation_generations').fetchone()[0] == generation_count
        assert conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0] == pool_count
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        conn.row_factory = sqlite3.Row
        checked = incompatible = 0
        for row in conn.execute('SELECT id,pool_key,input_fingerprint,purpose,content_digest,eligible_count '
                                'FROM recommendation_pools WHERE eligible_count BETWEEN 1 AND 128 '
                                'ORDER BY id LIMIT 64').fetchall():
            candidates = []
            for item in conn.execute('SELECT recording_id,raw_key,score,intensity_band,genre_key '
                                     'FROM recommendation_candidates WHERE pool_id=? ORDER BY rank', (row['id'],)):
                owner = (recommendation_pools.Candidate(item['recording_id'], item['score'],
                         item['intensity_band'], item['genre_key']) if item['recording_id'] is not None else
                         recommendation_pools.UnresolvedCandidate(item['raw_key'], item['score'],
                         item['intensity_band'], item['genre_key']))
                candidates.append(owner)
            if len(candidates) != row['eligible_count']:
                continue
            fresh = recommendation_pools.prepare(row['pool_key'], row['input_fingerprint'],
                                                 row['purpose'], candidates)
            plan = recommendation_plan.Plan('actual-reuse-check', 1, 1,
                (recommendation_plan.Slot('home', 'all', 'wheelhouse', fresh),))
            recent = {('home', 'all', 'wheelhouse'): [(
                row['id'], row['pool_key'], row['input_fingerprint'], row['purpose'],
                len(candidates), row['content_digest'])]}
            options = list(bundle_plan.reuse_options(plan, recent))
            assert options == [(fresh.content_digest,
                                [(row['id'], fresh)] if row['content_digest'] == fresh.content_digest else [])]
            bundle_plan.reuse(plan, {fresh.content_digest: fresh} if options[0][1] else {})
            checked += 1
            incompatible += row['content_digest'] != fresh.content_digest
        print({'migration_seconds': round(perf_counter() - started, 2),
               'removed_archive_indexes': archived_indexes,
               'served_impressions': before[0], 'generations': generation_count,
               'ranked_pools': pool_count, 'reuse_checked': checked, 'incompatible_pools': incompatible})
        assert checked > 0
