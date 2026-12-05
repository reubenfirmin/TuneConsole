"""Groom a private Library before/after a coordinated provider publication."""
from contextlib import closing
import json
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import WorkerCoordinator
from yt_playlist.rec import group_graph, live_group_worker
from yt_playlist.repos import live_group_queries


@pytest.mark.parametrize('enrichment_first', [False, True], ids=['grooming-first', 'enrichment-first'])
def test_grooming_and_enrichment_publish_in_coordinator_order(enrichment_first):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed Library snapshot')
    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()
        progress = group_graph._cursor(store)
        now = max(time.time(), progress.get('window_at', 0) + group_graph.GROOM_INTERVAL)
        providers = [name for name, _fingerprint, status in
                     store.enrichment_queue.repository.provider_configuration(None)
                     if status == 'available']
        batch = store.enrichment_queue.next_enrich_batch(40, providers=providers, now=now)
        assert batch, 'Requires the actual pending provider queue'
        active = {row['recording_id'] for row in batch}
        before = live_group_queries.member_states(conn)
        pools = [tuple(row) for row in conn.execute('SELECT id FROM recommendation_pools')]
        ranks = conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0]
        observed = []

        def publish_provider_result():
            # Controlled publication for real queued subjects. Provider network
            # behavior is outside this check; writer ownership is the contract.
            with conn:
                conn.execute('''UPDATE rec_musical_sources SET revision=revision+1
                    WHERE source_key IN (SELECT source_key FROM rec_musical_links
                                         WHERE recording_id=?)''', (batch[0]['recording_id'],))
            observed.append('enrichment')

        def groom():
            result = live_group_worker.groom_batch(store, now)
            observed.append('grooming')
            return result

        coordinator = WorkerCoordinator(store)
        started = time.perf_counter()
        try:
            first, second = ((publish_provider_result, groom) if enrichment_first
                             else (groom, publish_provider_result))
            results = [coordinator.submit(first), coordinator.submit(second)]
            values = [future.result(120) for future in results]
            assert values[1 if enrichment_first else 0]
        finally:
            coordinator.shutdown()
            assert coordinator.join(5)
        assert observed == (['enrichment', 'grooming'] if enrichment_first
                            else ['grooming', 'enrichment'])
        seconds = time.perf_counter() - started
        after = live_group_queries.member_states(conn)
        visited = {key for key, state in after.items()
                   if state[1] is not None and state != before.get(key)}
        assert visited
        assert [tuple(row) for row in conn.execute('SELECT id FROM recommendation_pools')] == pools
        assert conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0] == ranks
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
        report = {'seconds': seconds, 'enrichment_first': enrichment_first,
                  'ordered_batch': [row['recording_id'] for row in batch],
                  'active': len(active), 'order': observed,
                  'visited': len(visited), 'published': True,
                  'cursor': group_graph._cursor(store)}
        report_file('group-enrichment-coordinator.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, sort_keys=True))
