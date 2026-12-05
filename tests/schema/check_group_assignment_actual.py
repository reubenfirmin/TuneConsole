"""Recover visited but unassigned Library songs on a private actual-library image."""
from contextlib import closing
import json
import time
from time import perf_counter

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.rec import group_graph, live_group_worker
from yt_playlist.repos import group_neighbor_inputs, live_group_queries, recording_neighbor_edges


def test_visited_library_tracks_receive_initial_membership():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed Library snapshot')
    store = Store(path)
    with closing(store.conn) as conn:
        store.init_schema()
        original = live_group_queries.member_states(conn)
        pending_before = recording_neighbor_edges.pending_audio_remeasurement(conn)
        controlled = None
        for recording_id, state in original.items():
            if state[0] is None or recording_id in pending_before:
                continue
            peer_groups = {original[peer][0] for peer, _score, support in
                           recording_neighbor_edges.neighbors(conn, recording_id, limit=32)
                           if support > 0 and peer in original and original[peer][0] is not None}
            if peer_groups:
                controlled = recording_id, peer_groups
                with conn.atomic():
                    conn.execute('UPDATE group_members SET group_id=NULL, groomed_input_digest=zeroblob(32) '
                                 'WHERE recording_id=?', (recording_id,))
                break
        assert controlled is not None, 'This check requires an actual supported group route'
        before = live_group_queries.member_states(conn)
        targets = {recording_id for recording_id, state in before.items()
                   if state[0] is None and state[1] is not None}
        assert targets, 'This check requires the visited, unassigned population'
        evidence, library = group_graph._evidence(store)
        keys = [row.sound.key for row in evidence]
        metadata = group_neighbor_inputs.recording_descriptions(conn, keys)
        prepared = {library[row.sound.key][0] for row in evidence}
        audio_pending = recording_neighbor_edges.pending_audio_remeasurement(conn)
        protected_edges = {tuple(row) for row in conn.execute('SELECT * FROM recording_neighbor_edges')
                           if row[0] in audio_pending or row[1] in audio_pending}
        eligible = (targets & prepared) - audio_pending
        assert eligible
        described = {library[row.sound.key][0] for row in evidence
                     if row.artist is not None or row.sound.genre or row.sound.family
                     or any(row.sound.support) or row.measured_vibes}
        required = eligible & described
        linked = {recording_id for recording_id in targets
                  if recording_neighbor_edges.neighbors(conn, recording_id, limit=len(evidence))}
        required |= linked
        pools = [tuple(row) for row in conn.execute('SELECT id FROM recommendation_pools')]
        ranks = conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0]
        groups_before = len(live_group_queries.definitions(conn))
        batches = []
        for turn in range((len(before) + group_graph.GROOM_BATCH - 1) // group_graph.GROOM_BATCH + 1):
            started = perf_counter()
            assert live_group_worker._groom_batch(store, time.time() + turn)
            current = live_group_queries.member_states(conn)
            remaining = {recording_id for recording_id in targets if current[recording_id][0] is None}
            batches.append({'seconds': perf_counter() - started,
                            'remaining': len(remaining), 'linked_remaining': len(remaining & linked)})
            if not (remaining & required):
                break
            if len(batches) > 1 and batches[-2]['remaining'] == len(remaining):
                break
        remaining_rows = [{'recording_id': library[key][0], 'key': key, 'metadata': metadata.get(key),
                           'artist': row.artist, 'genre': row.sound.genre, 'family': row.sound.family}
                          for row in evidence if (key := row.sound.key) in library
                          and library[key][0] in remaining]
        report = {'targets': len(targets), 'eligible': len(eligible), 'linked': len(linked),
                  'audio_pending': len(targets & audio_pending), 'batches': batches,
                  'with_musical_evidence': len(required),
                  'controlled_linked_recording': controlled[0],
                  'controlled_peer_groups': sorted(controlled[1]),
                  'controlled_result_group': current[controlled[0]][0],
                  'new_groups': len(live_group_queries.definitions(conn)) - groups_before,
                  'remaining': remaining_rows}
        report_file('initial-group-assignment.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, sort_keys=True))
        assert not (remaining & required), report
        assert all(current[recording_id][1] is not None for recording_id in required)
        assert all(current[recording_id][0] is None for recording_id in eligible - required)
        assert current[controlled[0]][0] in controlled[1]
        assert {tuple(row) for row in conn.execute('SELECT * FROM recording_neighbor_edges')
                if row[0] in audio_pending or row[1] in audio_pending} == protected_edges
        assert [tuple(row) for row in conn.execute('SELECT id FROM recommendation_pools')] == pools
        assert conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0] == ranks
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
