"""Group routes reflect supported crossings across current Library members."""
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.repos import live_group_queries


def test_group_adjacency_weights_member_coverage_and_keeps_current_library_scope(monkeypatch):
    with sqlite3.connect(':memory:') as conn:
        conn.executescript('''
            CREATE TABLE group_members(recording_id INTEGER PRIMARY KEY,group_id INTEGER);
            INSERT INTO group_members VALUES(1,30),(2,10),(3,30),(4,10),(5,20),(6,20),(7,NULL);
            CREATE TABLE recording_neighbor_edges(recording_a_id INTEGER,recording_b_id INTEGER,
                likeness REAL,evidence_support REAL);
            INSERT INTO recording_neighbor_edges VALUES
                (1,2,.8,.1),(2,3,.8,.3),(3,4,.7,.9),
                (1,3,.99,1),(2,5,.6,.4),(1,5,.6,.2),
                (1,6,1,1),(1,7,1,1);
        ''')
        monkeypatch.setattr(live_group_queries, 'LIBRARY_RECORDINGS_SQL',
                            'SELECT recording_id FROM group_members WHERE recording_id<>6')
        adjacent = live_group_queries.adjacency_map(conn)
        assert live_group_queries.adjacent_groups(conn, 10) == adjacent[10]
        assert live_group_queries.adjacent_groups(conn, 30) == adjacent[30]
        assert live_group_queries.adjacent_groups(conn, 20) == adjacent[20]
        assert live_group_queries.adjacent_groups(conn, 999) == []
        # The liked-landscape subset still uses all Library members of each
        # selected group, and excludes edges to groups outside the display.
        assert live_group_queries._group_crossings(conn, group_ids={10, 20}) == [
            pytest.approx((10, 20, .6, .8 / 3))]
        # Each recording contributes its strongest supported crossing once.
        # For 10/30: supports .3, .9, .1, .9 across four Library members.
        assert adjacent[10] == [pytest.approx((30, 1.58 / 2.2, 2.2 / 4)),
                                pytest.approx((20, .6, .8 / 3))]
        assert adjacent[30] == [pytest.approx((10, 1.58 / 2.2, 2.2 / 4)),
                                pytest.approx((20, .6, .4 / 3))]
        assert adjacent[20] == [pytest.approx((10, .6, .8 / 3)),
                                pytest.approx((30, .6, .4 / 3))]

        conn.execute('UPDATE group_members SET group_id=20 WHERE recording_id=3')
        assert live_group_queries.adjacency_map(conn)[10] == [
            pytest.approx((20, 1.74 / 2.5, 2.5 / 4)), pytest.approx((30, .8, .2 / 3))]
        assert live_group_queries.adjacent_groups(conn, 10) == live_group_queries.adjacency_map(conn)[10]


def test_crossing_ties_keep_strongest_likeness_then_support(monkeypatch):
    with sqlite3.connect(':memory:') as conn:
        conn.executescript('''
            CREATE TABLE group_members(recording_id INTEGER PRIMARY KEY,group_id INTEGER);
            INSERT INTO group_members VALUES(1,1),(2,2),(3,2),(4,2);
            CREATE TABLE recording_neighbor_edges(recording_a_id INTEGER,recording_b_id INTEGER,
                likeness REAL,evidence_support REAL);
            INSERT INTO recording_neighbor_edges VALUES(1,2,.5,1),(1,3,1,.5),(1,4,0,1);
        ''')
        monkeypatch.setattr(live_group_queries, 'LIBRARY_RECORDINGS_SQL',
                            'SELECT recording_id FROM group_members')
        # The common endpoint chooses the full-likeness link on equal weighted
        # strength; the zero-likeness endpoint still contributes known support.
        assert live_group_queries.adjacent_groups(conn, 1) == [pytest.approx((2, 1.5 / 3, 3 / 4))]
        assert live_group_queries.adjacency_map(conn, from_groups={1, 2}) == live_group_queries.adjacency_map(conn)
        assert live_group_queries.adjacency_map(conn, from_groups={1}) == {
            1: live_group_queries.adjacent_groups(conn, 1)}
        assert live_group_queries.adjacency_map(conn, from_groups=set()) == {}


def test_one_weak_pair_does_not_outweigh_supported_group_crossings(monkeypatch):
    with sqlite3.connect(':memory:') as conn:
        conn.executescript('''
            CREATE TABLE group_members(recording_id INTEGER PRIMARY KEY,group_id INTEGER);
            CREATE TABLE recording_neighbor_edges(recording_a_id INTEGER,recording_b_id INTEGER,
                likeness REAL,evidence_support REAL);
            INSERT INTO recording_neighbor_edges VALUES(1,11,.995,.195),
                (1,21,.8,1),(2,22,.8,1),(3,23,.8,1);
        ''')
        conn.executemany('INSERT INTO group_members VALUES(?,?)',
                         [(recording, (recording - 1) // 10 + 1) for recording in range(1, 31)])
        monkeypatch.setattr(live_group_queries, 'LIBRARY_RECORDINGS_SQL',
                            'SELECT recording_id FROM group_members')
        nearby = live_group_queries.adjacency_map(conn)[1]
        assert nearby == [pytest.approx((3, .8, .3)), pytest.approx((2, .995, .0195))]
        # The low-support route is retained for exploration.
        assert live_group_queries.adjacent_groups(conn, 1) == nearby
        # Additional links from the same source cannot count that member twice.
        conn.execute('INSERT INTO recording_neighbor_edges VALUES(1,12,.995,.195)')
        assert live_group_queries.adjacency_map(conn)[1][1] == pytest.approx((2, .995, .02925))
