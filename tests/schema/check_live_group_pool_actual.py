"""Inspect publication ownership on a private actual-Library snapshot."""
from contextlib import closing

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.core.store import Store


def test_actual_library_ranked_pool_owners_and_retirement():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed Library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        pools = store.conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0]
        candidates = store.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0]
        current = store.conn.execute('''SELECT count(DISTINCT m.pool_id)
            FROM recommendation_surface_pools m
            JOIN recommendation_generation_surfaces h
              ON h.generation_id=m.generation_id AND h.surface=m.surface AND h.selected=1''').fetchone()[0]
        by_surface = [tuple(row) for row in store.conn.execute('''SELECT h.surface,count(DISTINCT m.pool_id)
            FROM recommendation_surface_pools m
            JOIN recommendation_generation_surfaces h
              ON h.generation_id=m.generation_id AND h.surface=m.surface AND h.selected=1
            GROUP BY h.surface ORDER BY h.surface''')]
        unattached = store.conn.execute('''SELECT count(*) FROM recommendation_pools p
            WHERE NOT EXISTS (SELECT 1 FROM recommendation_surface_pools m WHERE m.pool_id=p.id)''').fetchone()[0]
        statuses = [tuple(row) for row in store.conn.execute(
            'SELECT status,count(*) FROM recommendation_generations GROUP BY status ORDER BY status')]
        print({'pools': pools, 'candidates': candidates, 'selected_pools': current,
               'selected_by_surface': by_surface, 'unattached_pools': unattached,
               'generation_statuses': statuses,
               'retirement_pending': store.recommendations.retirement_pending()})
        assert current <= pools
