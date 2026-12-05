"""Check real grooming coverage with the actual Library's enrichment queues intact."""
from contextlib import closing
import json
import logging
import time
from time import perf_counter

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.controllers.recommendation_jobs import GroupCommands
from yt_playlist.core.store import Store
from yt_playlist.rec import group_graph
from yt_playlist.repos import group_neighbor_inputs, live_group_queries, recording_neighbor_edges


def test_due_group_job_grooms_queued_members_without_draining_enrichment():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed Library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time.time()
        assert not group_graph.initial_due(store)
        assert group_graph.groom_due(store, now)
        before = live_group_queries.member_states(store.conn)
        queued = group_neighbor_inputs.pending_grooming_evidence(store.conn)
        audio_pending = recording_neighbor_edges.pending_audio_remeasurement(store.conn)
        ungroomed = {recording_id for recording_id, state in before.items() if state[1] is None}
        queued_ungroomed = (queued & ungroomed) - audio_pending
        assert queued_ungroomed, 'This check needs the real queued, ungroomed workload'
        pools = [tuple(row) for row in store.conn.execute('SELECT id FROM recommendation_pools')]
        ranks = store.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0]
        timings = {}

        def stage(name, operation, *args):
            started = perf_counter()
            result = operation(*args)
            timings[name] = perf_counter() - started
            return result

        commands = GroupCommands(store, lambda: now, stage, lambda: False,
                                 logging.getLogger(__name__))
        outcome = commands.prepare()
        assert outcome.state == 'ready'
        after = live_group_queries.member_states(store.conn)
        visited = {recording_id for recording_id, state in after.items()
                   if state != before.get(recording_id) and state[1] is not None}
        first_visits = visited & ungroomed
        assert first_visits & queued_ungroomed
        assert 0 < len(visited) <= group_graph.GROOM_BATCH
        assert group_neighbor_inputs.pending_grooming_evidence(store.conn) == queued
        assert group_graph._cursor(store)['at'] == now
        assert [tuple(row) for row in store.conn.execute('SELECT id FROM recommendation_pools')] == pools
        assert store.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0] == ranks
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
        print(json.dumps({
            'members': len(before),
            'groomed_before': len(before) - len(ungroomed),
            'groomed_after': sum(state[1] is not None for state in after.values()),
            'queued_members': len(queued & before.keys()),
            'audio_pending_members': len(audio_pending & before.keys()),
            'queued_ungroomed_before': len(queued_ungroomed),
            'batch_visits': len(visited),
            'first_visits': len(first_visits),
            'queued_first_visits': len(first_visits & queued),
            'stages_seconds': timings,
            'cursor': group_graph._cursor(store),
        }, sort_keys=True))
