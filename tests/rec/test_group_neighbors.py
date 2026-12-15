"""Independent checks for sparse supported musical adjacency."""
from contextlib import closing
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.rec import group_neighbors, group_similarity
from yt_playlist.repos import graph_gap, recording_neighbor_edges
from yt_playlist.core.migrations import recording_neighbor_edges as neighbor_schema


def row(key, genre='', sound=None, artist=None, albums=(), playlists=()):
    values = (sound,) + (0,) * (len(group_similarity.DIMENSIONS) - 1) if sound is not None else (
        (0,) * len(group_similarity.DIMENSIONS))
    support = (1,) + (0,) * (len(group_similarity.DIMENSIONS) - 1) if sound is not None else (
        (0,) * len(group_similarity.DIMENSIONS))
    recording = group_similarity.Recording(key, genre, genre, None, values, support, 'test')
    return group_similarity.likeness_recording(recording, artist=artist,
                                               albums=albums, playlists=playlists)


def test_weak_supported_crossing_survives_without_a_fixed_score_cutoff():
    rows = [row('a', 'rock'), row('b', 'jazz')]
    membership = {'a': 'first', 'b': 'second'}
    graph = group_neighbors.build(rows, membership)
    assert group_neighbors.recording_neighbors(graph, 'a') == [('b', .2, .25)]
    assert graph['edges'] == [[0, 1, 200, 250]]
    assert group_neighbors.group_neighbors(graph, membership, 'first') == [('second', .2, .25)]


def test_missing_evidence_cannot_invent_a_link_and_new_sound_can_connect_areas():
    empty = group_neighbors.build([row('a'), row('b')], {'a': 'first', 'b': 'second'})
    assert empty['neighbors'] == [[], []]
    assert empty['edges'] == []
    membership = {'a': 'first', 'b': 'second'}
    measured = group_neighbors.build([row('a', 'rock', sound=.5), row('b', 'jazz', sound=.5)], membership)
    assert group_neighbors.recording_neighbors(measured, 'a')[0][0] == 'b'
    assert group_neighbors.recording_neighbors(measured, 'a')[0][1] > .2
    assert group_neighbors.group_neighbors(measured, membership, 'first')[0][0] == 'second'


def test_current_audio_measurements_connect_tracks_without_provider_sound_fields():
    version = 'ignored-old-fixture-stamp'
    fit = {'cruise': {'score': .7, 'support': 1., 'source': 'audio_measurement',
                      'inputs_version': version}}
    empty = row('a').sound
    rows = [group_similarity.likeness_recording(empty, vibe_fits=fit),
            group_similarity.likeness_recording(row('b').sound, vibe_fits=fit)]
    graph = group_neighbors.build(rows)
    assert graph['edges'] == [[0, 1, 700, 350]]


def test_measured_only_recording_retrieves_a_measured_peer_in_a_larger_catalog():
    unmeasured = [row(f'{index:04}') for index in range(80)]
    initial = group_neighbors.NeighborIndex(unmeasured)
    peer = next(index for index in range(1, len(unmeasured))
                if index not in initial.candidates(0))
    fit = {'cruise': {'score': .7, 'support': 1., 'source': 'audio_measurement',
                      'inputs_version': 'ignored-old-fixture-stamp'}}
    measured = list(unmeasured)
    for index in (0, peer):
        measured[index] = group_similarity.likeness_recording(
            unmeasured[index].sound, vibe_fits=fit)
    assert peer in group_neighbors.NeighborIndex(measured).candidates(0)


def test_candidates_and_retained_neighbors_remain_bounded_in_large_bucket():
    rows = [row(f'{index:04}', 'rock') for index in range(300)]
    graph = group_neighbors.build(rows)
    assert graph['candidate_count'] <= len(rows) * group_neighbors.MAX_CANDIDATES
    assert len(graph['edges']) <= len(rows) * group_neighbors.NEIGHBORS
    assert all(left < right for left, right, _score, _support in graph['edges'])
    assert group_neighbors.recording_neighbors(graph, 'missing') == []


def test_candidate_cursor_visits_distinct_bounded_slices_of_large_postings():
    rows = [row(f'{index:04}', 'rock') for index in range(300)]
    index = group_neighbors.NeighborIndex(rows)
    first = index.candidates(0, cursor=0)
    second = index.candidates(0, cursor=1)
    assert len(first) <= group_neighbors.MAX_CANDIDATES
    assert len(second) <= group_neighbors.MAX_CANDIDATES
    assert first != second
    assert len(set(first) | set(second)) > len(first)


def test_split_candidates_keep_scored_peers_before_sparse_edge_pruning():
    rows = [row(f'{index:04}', 'rock', sound=.5) for index in range(300)]
    index = group_neighbors.NeighborIndex(rows)
    scored = {}
    retained, inspected = index.nominate(0, scored=scored)
    assert set(retained) < set(scored)
    assert len(retained) == group_neighbors.NEIGHBORS
    assert len(scored) == inspected <= group_neighbors.MAX_CANDIDATES
    assert all(score.support > 0 for score in scored.values())


def test_local_revision_keeps_a_link_nominated_by_its_other_endpoint():
    index = group_neighbors.NeighborIndex([row('a', 'rock'), row('b', 'rock'), row('c', 'rock')])
    index.candidates = lambda source, cursor=0: [2] if source == 0 else [0]
    retained, inspected = group_neighbors.local_edges(index, 0, [1], {}, {})
    assert set(retained) == {1, 2}
    assert retained[1].support > 0
    assert inspected == 2


def test_local_revision_keeps_a_better_published_link_after_cursor_moves():
    rows = [row('a', 'rock', sound=.5), row('b', 'rock', sound=.5)]
    rows.extend(row(f'c{number:02}', 'rock', sound=.9) for number in range(9))
    index = group_neighbors.NeighborIndex(rows)
    index.candidates = lambda source, cursor=0: list(range(2, 11)) if source == 0 else []
    retained, inspected = group_neighbors.local_edges(index, 0, [1], {}, {0: 3})
    assert 1 in retained
    assert len(retained) == group_neighbors.NEIGHBORS
    assert inspected == 10


def test_group_links_keep_a_rare_crossing_and_ignore_within_group_edges():
    rows = [row('a', 'rock', sound=.2), row('b', 'rock', sound=.25),
            row('c', 'jazz', sound=.2), row('d', 'jazz', sound=.9)]
    graph = group_neighbors.build(rows, {'a': 'first', 'b': 'first',
                                         'c': 'second', 'd': 'second'})
    links = group_neighbors.group_neighbors(graph, {'a': 'first', 'b': 'first',
                                                    'c': 'second', 'd': 'second'}, 'first')
    assert [link[0] for link in links] == ['second']


def test_group_boundaries_change_without_rebuilding_track_edges():
    rows = [row('a', 'rock'), row('b', 'rock'), row('c', 'jazz')]
    graph = group_neighbors.build(rows)
    before = group_neighbors.group_neighbors(graph, {'a': 1, 'b': 1, 'c': 2}, 1)
    after = group_neighbors.group_neighbors(graph, {'a': 1, 'b': 2, 'c': 2}, 1)
    assert before == [(2, .2, .25)]
    assert after[0][0] == 2
    assert graph['edges'] == group_neighbors.build(rows)['edges']


def test_unordered_live_edge_is_visible_from_either_endpoint_and_revised_in_place():
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute('CREATE TABLE recordings(id INTEGER PRIMARY KEY)')
        conn.executemany('INSERT INTO recordings(id) VALUES (?)', [(1,), (2,)])
        conn.execute('PRAGMA foreign_keys=ON')
        neighbor_schema.install(conn, None)
        digest = bytes(32)
        recording_neighbor_edges.update_pairs(conn, put=[(1, 2, .2, .25, digest, 1.)])
        assert recording_neighbor_edges.neighbors(conn, 1) == [(2, .2, .25)]
        assert recording_neighbor_edges.neighbors(conn, 2) == [(1, .2, .25)]
        recording_neighbor_edges.update_pairs(conn, put=[(1, 2, .8, .75, digest, 2.)])
        assert recording_neighbor_edges.neighbors(conn, 2) == [(1, .8, .75)]
        assert conn.execute('SELECT count(*) FROM recording_neighbor_edges').fetchone()[0] == 1
        recording_neighbor_edges.update_pairs(conn, remove=[(1, 2)])
        assert recording_neighbor_edges.neighbors(conn, 1) == []


def test_remeasurement_keeps_last_link_until_queued_audio_work_settles():
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.executescript('''
            CREATE TABLE recordings(id INTEGER PRIMARY KEY,identity_key TEXT);
            CREATE TABLE content_refresh_queue(identity_key TEXT PRIMARY KEY);
            CREATE TABLE recording_vibes(recording_id INTEGER,source TEXT);
            CREATE TABLE sample_attributes(recording_id INTEGER,file_status TEXT);
            INSERT INTO recordings VALUES(1,'a'),(2,'b'),(3,'c');
            INSERT INTO content_refresh_queue VALUES ('a');
            INSERT INTO recording_vibes VALUES(1,'audio_measurement'),
                                                   (3,'audio_measurement');
            INSERT INTO sample_attributes VALUES(1,'ready');
        ''')
        neighbor_schema.install(conn, None)
        old = (1, 2, .8, .7, bytes(32), 1.)
        revised = (1, 2, .2, .25, bytes([1]) * 32, 2.)
        recording_neighbor_edges.update_pairs(conn, put=[old])
        pending = recording_neighbor_edges.pending_audio_remeasurement(conn)
        assert pending == {1}
        recording_neighbor_edges.replace_current(conn, [], pending_audio=pending)
        assert recording_neighbor_edges.neighbors(conn, 1) == [(2, .8, .7)]
        recording_neighbor_edges.replace_current(conn, [revised], pending_audio=pending)
        assert conn.execute('SELECT likeness,scored_at FROM recording_neighbor_edges').fetchone() == (.8, 1.)
        assert recording_neighbor_edges.pending_audio_remeasurement(conn) == {1}
        conn.execute('DELETE FROM content_refresh_queue')
        assert recording_neighbor_edges.pending_audio_remeasurement(conn) == set()
        recording_neighbor_edges.replace_current(conn, [revised])
        assert conn.execute('SELECT likeness,scored_at FROM recording_neighbor_edges').fetchone() == (.2, 2.)
        recording_neighbor_edges.replace_current(conn, [])
        assert recording_neighbor_edges.neighbors(conn, 1) == []


def test_live_group_adjacency_uses_supported_members_and_current_membership(monkeypatch):
    from yt_playlist.repos import live_group_queries
    monkeypatch.setattr(live_group_queries, 'LIBRARY_RECORDINGS_SQL',
                        'SELECT id recording_id FROM recordings')
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.executescript('''
            CREATE TABLE recordings(id INTEGER PRIMARY KEY);
            CREATE TABLE group_members(recording_id INTEGER,group_id INTEGER);
            INSERT INTO recordings VALUES(1),(2),(3),(4);
            INSERT INTO group_members VALUES(1,1),(2,1),(3,2),(4,3);
        ''')
        neighbor_schema.install(conn, None)
        recording_neighbor_edges.update_pairs(conn, put=[
            (1, 3, .4, .8, bytes(32), 1.),
            (2, 3, .6, .2, bytes(32), 1.),
            (1, 4, .3, .9, bytes(32), 1.),
        ])
        assert recording_neighbor_edges.adjacent_groups(conn, 1) == [
            pytest.approx((2, .76 / 1.8, 1.8 / 3)), pytest.approx((3, .3, 1.8 / 3))]
        conn.execute('UPDATE group_members SET group_id=3 WHERE recording_id=3')
        assert recording_neighbor_edges.adjacent_groups(conn, 1) == [
            pytest.approx((3, 1.03 / 2.7, 2.7 / 4))]


def test_local_edge_revision_does_not_rewrite_unrelated_neighborhoods():
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute('CREATE TABLE recordings(id INTEGER PRIMARY KEY)')
        conn.executemany('INSERT INTO recordings VALUES (?)', [(1,), (2,), (3,), (4,)])
        neighbor_schema.install(conn, None)
        digest = bytes(32)
        recording_neighbor_edges.update_pairs(conn, put=[
            (1, 2, .8, .7, digest, 1.), (2, 3, .4, .3, digest, 1.),
            (3, 4, .6, .4, digest, 1.),
        ])
        recording_neighbor_edges.replace_incident(conn, 2, [
            (2, 3, .5, .3, bytes([1]) * 32, 2.),
        ])
        assert recording_neighbor_edges.neighbors(conn, 1) == []
        assert recording_neighbor_edges.neighbors(conn, 2) == [(3, .5, .3)]
        assert recording_neighbor_edges.neighbors(conn, 4) == [(3, .6, .4)]


def test_partial_first_graph_sweep_does_not_mark_other_grouped_tracks_as_gaps():
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.executescript('''
            CREATE TABLE collection_file_writes(kind TEXT,owner_id TEXT,file_status TEXT);
            CREATE TABLE taste_groups(id INTEGER,name TEXT);
            CREATE TABLE group_members(group_id INTEGER,recording_id INTEGER);
            CREATE TABLE recording_neighbor_edges(recording_a_id INTEGER,recording_b_id INTEGER);
            INSERT INTO taste_groups VALUES(1,'Group');
            INSERT INTO group_members VALUES(1,1),(1,2);
            INSERT INTO recording_neighbor_edges VALUES(1,3);
        ''')
        query = f'SELECT {graph_gap.sql("t")} FROM (SELECT ? recording_id) t'
        assert conn.execute(query, (2,)).fetchone()[0] == 0
        assert conn.execute(query, (4,)).fetchone()[0] == 1
        conn.execute(
            "INSERT INTO collection_file_writes VALUES ('worker-documents','graph_initial_sweep_complete','ready')"
        )
        assert conn.execute(query, (2,)).fetchone()[0] == 1
