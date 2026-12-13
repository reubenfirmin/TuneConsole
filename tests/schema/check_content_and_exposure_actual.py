"""Verify actual work, exposure history and continuation on a private library."""
from contextlib import closing
import json
import time

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import content_and_exposure, regular, migrate
from yt_playlist.rec.progressive import Preparation
from yt_playlist.rec import recording_ranking
from yt_playlist.repos.state_document_files import WORKERS
from yt_playlist.repos import content_work, recommendation_impressions


def test_content_and_exposure_upgrade(monkeypatch):
    path = managed_database()
    if not path:
        pytest.skip('Run through the library manager')
    store = Store(path)
    with closing(store.conn) as conn:
        boundary = next(i for i, c in enumerate(regular.CHANGES) if c.name == content_and_exposure.NAME)
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, prepare_change=lambda name, now: store._application.prepare_migration(store, name, now))
        with conn.atomic():
            key, = conn.execute('SELECT identity_key FROM recordings WHERE has_saved_source LIMIT 1').fetchone()
            content_work.enqueue(conn, [key, 'removed:2100'])
            conn.execute("INSERT INTO settings VALUES('recommendation_impression_counts:account:2067',?)",
                         (json.dumps({'one': [1, 11], 'many': [4, 20]}),))
        expected = list(map(tuple, conn.execute('SELECT identity_key,position,revision FROM content_refreshes ORDER BY position')))
        counts = {surface.split(':', 1)[1]: json.loads(raw) for surface, raw in conn.execute(
            "SELECT key,value FROM settings WHERE key GLOB 'recommendation_impression_counts:*'")}
        explore = """SELECT c.recording_id,c.order_key FROM recommendation_surface_pools m
                     JOIN recommendation_generation_surfaces h USING(generation_id,surface)
                     JOIN recommendation_candidates c ON c.pool_id=m.pool_id
                     WHERE h.selected=1 AND m.surface='home' AND m.mode_key='all' AND m.purpose='explore'
                     ORDER BY c.order_key,c.recording_id"""
        original = [row[0] for row in conn.execute(explore)]
        store.init_schema()
        migrated = conn.execute("""SELECT c.recording_id,c.order_key FROM recommendation_pools p
            JOIN recommendation_candidates c ON c.pool_id=p.id
            WHERE p.surface='home' AND p.mode_key='all' AND p.pool_key='explore'
            ORDER BY c.order_key,c.recording_id""").fetchall()
        assert [row[0] for row in migrated] == original
        assert all(-1 <= row[1] <= 0 for row in migrated)
        print('Retained Explore positions', len(original))
        assert not conn.execute("SELECT 1 FROM settings WHERE key GLOB 'content_pending*' "
                                "OR key GLOB 'recommendation_impression_counts:*'").fetchone()
    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()
        assert list(map(tuple, conn.execute('SELECT identity_key,position,revision FROM content_refreshes ORDER BY position'))) == expected
        for surface, values in counts.items():
            assert recommendation_impressions.counts(conn, surface) == values
        assert dict(conn.execute("SELECT subject,first_shown FROM recommendation_exposure_counts "
                                 "WHERE surface='account:2067'")) == {'one': 11, 'many': None}
        cards = counts.get('card', {}).get('cards', (0,))[0]
        assert store.rec_ledger.bump_card_view('cards', time.time()) == cards + 1
        worker = Preparation(store)
        worker.turns.source_turn = False
        pending = store.prepared_content.pending(worker.batch)
        assert worker.capture(time.time())
        assert set(pending).isdisjoint(store.prepared_content.pending(worker.batch))
        print('Migrated pending identities, processed batch, exposures', len(expected), len(pending),
              sum(map(len, counts.values())))
        now = time.time()
        assert recording_ranking.run_batch(store, now)
        progress = WORKERS.read(conn, 'recording_rank_progress')
        assert progress[1]
        pool = store.recommendations.pool('home', 'all', 'explore')
        touched = conn.execute('SELECT count(*) FROM recommendation_candidates WHERE pool_id=? AND evaluated_at=?',
                               (pool['id'], now)).fetchone()[0]
        print('First ranking batch seconds, Explore evaluations, cursor', time.time() - now, touched, progress)
        assert 0 < touched <= min(64, pool['eligible_count'])
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        assert store.rec_ledger.card_views('cards') == cards + 1
        assert set(pending).isdisjoint(store.prepared_content.pending(-1))
        assert WORKERS.read(store.conn, 'recording_rank_progress') == progress
        now = time.time()
        assert recording_ranking.run_batch(store, now)
        assert WORKERS.read(store.conn, 'recording_rank_progress')[1] < progress[1]
        assert store.recommendations.pool('home', 'all', 'explore')['id'] == pool['id']
        print('Resumed batch seconds', time.time() - now)
