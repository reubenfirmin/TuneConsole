"""Exercise current group serving reads on a private migrated Library snapshot."""
from contextlib import closing
import time
from time import perf_counter

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.core.store import Store
from yt_playlist.rec import group_graph, group_home, group_viz, live_group_worker, rec_params
from yt_playlist.repos import live_group_queries


def test_current_library_home_and_radio_use_current_membership():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed Library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time.time()
        with store.read_view() as reader:
            head = group_viz.prepared(reader)
            assert head and 'generation' not in head
            assert sum(group['size'] for group in head['groups']) > 0
            assert live_group_queries.member_keys(reader.conn)
            home = group_home.inputs(reader, now)
            assert home is not None
            assert home['preview']['groups']
            maximum = rec_params.max_track_duration_s(reader)
            radio = reader.radio_catalog.starter_group_tracks(16, maximum)
            assert radio
            assert all(row['_radio_mode'] in home['by_version'] for row in radio)
        cards = group_home.assemble(store, now, 0, home)
        assert cards
        assert all(card['group_id'] in home['by_version'] and 'group_generation' not in card
                   for card in cards)
        if group_graph.initial_due(store):
            assert group_graph.prepare_initial(store, now)
        before = store.conn.execute('SELECT count(*) FROM recording_neighbor_edges').fetchone()[0]
        before_membership = dict(store.conn.execute('SELECT recording_id,group_id FROM group_members'))
        before_groups = store.conn.execute(
            'SELECT count(*) FROM taste_groups WHERE current_definition IS NOT NULL').fetchone()[0]
        cursor = group_graph._cursor(store)
        started = perf_counter()
        assert live_group_worker.groom_batch(
            store, max(now, cursor.get('at', 0) + group_graph.GROOM_INTERVAL))
        after = store.conn.execute('SELECT count(*) FROM recording_neighbor_edges').fetchone()[0]
        after_membership = dict(store.conn.execute('SELECT recording_id,group_id FROM group_members'))
        after_groups = store.conn.execute(
            'SELECT count(*) FROM taste_groups WHERE current_definition IS NOT NULL').fetchone()[0]
        sizes = sorted(row[0] for row in store.conn.execute(
            'SELECT count(*) FROM group_members WHERE group_id IS NOT NULL GROUP BY group_id'))
        edge_fits = [tuple(row) for row in store.conn.execute('''SELECT
            CASE WHEN a.group_id=b.group_id AND a.group_id IS NOT NULL THEN 'within' ELSE 'crossing' END,
            count(*),round(avg(e.likeness),3),round(avg(e.evidence_support),3)
            FROM recording_neighbor_edges e
            JOIN group_members a ON a.recording_id=e.recording_a_id
            JOIN group_members b ON b.recording_id=e.recording_b_id GROUP BY 1''')]
        linked_within = {recording_id for a, b in store.conn.execute('''
            SELECT e.recording_a_id,e.recording_b_id FROM recording_neighbor_edges e
            JOIN group_members a ON a.recording_id=e.recording_a_id
            JOIN group_members b ON b.recording_id=e.recording_b_id
            WHERE a.group_id=b.group_id AND a.group_id IS NOT NULL''')
            for recording_id in (a, b)}
        source_card = next(card for card in cards if card['tracks'] and card['lane'] != 'temporal')
        key = source_card['tracks'][0]['key']
        source_group = source_card['group_id']
        destination = next(group for group in head['groups']
                           if group['group_id'] != source_group and group['size'] >= 12)
        slot = ('home', home['recommendation_generation'], 'all', source_card['lane'])
        ranked_before, _ = store.recommendations.complete_candidates([slot], group_key=source_group)
        assert key in {track['key'] for track in ranked_before[slot]}
        pools_before = store.conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0]
        ranks_before = store.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0]
        home_head_before = store.recommendations.head('home')['id']
        recording_id, source_id = store.conn.execute('''SELECT m.recording_id,m.group_id
            FROM group_members m JOIN recordings r ON r.id=m.recording_id
            WHERE r.identity_key=?''', (key,)).fetchone()
        with store.conn:
            assert live_group_queries.advance(store.conn, recording_id, source_id,
                destination=destination['id'], digest=None, cursor=0)
        ranked_after, _ = store.recommendations.complete_candidates([slot], group_key=destination['group_id'])
        old_after, _ = store.recommendations.complete_candidates([slot], group_key=source_group)
        assert key in {track['key'] for track in ranked_after[slot]}
        assert key not in {track['key'] for track in old_after[slot]}
        assert store.recommendations.head('home')['id'] == home_head_before
        assert store.conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0] == pools_before
        assert store.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0] == ranks_before
        with store.read_view() as reader:
            updated_home = group_home.inputs(reader, now)
            assert updated_home['by_version'][destination['group_id']]['group_id'] == destination['group_id']
            refreshed = group_home.assemble(store, now, 0, updated_home)
            assert refreshed and all(live_group_queries.member_keys(reader.conn, [track['key']]).get(track['key'])
                                     == card['group_id'] for card in refreshed for track in card['tracks'])
            launch = reader.radio_catalog.launch_pools(key)
            assert launch['radio']['mode_key'] == destination['group_id']
        print({'groom_seconds': round(perf_counter() - started, 2),
               'edges_before': before, 'edges_after': after,
               'groups': len(head['groups']), 'home_cards': len(cards),
               'moves': sum(before_membership.get(key) != group for key, group in after_membership.items()),
               'new_groups': after_groups - before_groups,
               'size_min_median_p90_max': (sizes[0], sizes[len(sizes) // 2],
                                           sizes[int(len(sizes) * .9)], sizes[-1]),
               'singleton_groups': sum(size == 1 for size in sizes),
               'grouped_without_intragroup_edge': sum(
                   group is not None and recording_id not in linked_within
                   for recording_id, group in after_membership.items()),
               'ranked_pools': pools_before, 'ranked_candidates': ranks_before,
               'simulated_move_key': key,
               'edge_fits': edge_fits})
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
