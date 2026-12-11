"""Bound candidate coverage for flat-group Home cards on a private Library copy."""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import time

from yt_playlist.composition.store import Store
from yt_playlist.rec import group_fallback, group_graph, group_neighbors
from yt_playlist.repos import group_neighbor_inputs

CARD_SIZE = 12


def inspect():
    started = time.perf_counter()
    store = Store(Path('/library/state.db'))
    with closing(store.conn), store.read_view(preparation=True, seconds=None) as reader:
        evidence, library = group_graph._evidence(reader)
        membership = group_neighbor_inputs.current_membership(reader.conn)
        graph = group_neighbors.build(evidence, membership)
        by_id = {recording_id: key for key, (recording_id, _artist) in library.items()}
        groups = sorted(set(membership.values()))
        adjacency = {group: group_neighbors.group_neighbors(graph, membership, group)
                     for group in groups}
        generation, lane_recordings = group_neighbor_inputs.flat_home_lane_recordings(
            reader.conn, ('wheelhouse', 'explore', 'comfort'))
        lanes = {}
        for lane, recording_ids in lane_recordings.items():
            allowed = {by_id[recording_id] for recording_id in recording_ids if recording_id in by_id}
            counts = Counter(membership[key] for key in allowed if key in membership)
            ready = {group for group in groups if counts[group] >= CARD_SIZE}
            stages = {position: [] for position in (0, 1, 2, 4, 8)}
            for group in groups:
                ordered = [group] + [other for other, _score, _support in adjacency[group]]
                for position in stages:
                    stages[position].append(sum(counts[other] for other in ordered[:position + 1]))
            lanes[lane] = {
                'ranked_recordings': len(allowed),
                'groups_with_12': {str(position): sum(count >= CARD_SIZE for count in totals)
                                   for position, totals in stages.items()},
                'groups_with_single_ready_destination': {
                    str(hops): sum(group_fallback.destination(group, ready, adjacency.get,
                        maximum_hops=hops) is not None for group in groups)
                    for hops in (0, 1, 2, 3)},
                'groups_sampled': len(groups),
                'groups_below_12_after_8_adjacent': sum(
                    count < CARD_SIZE for count in stages[8]),
                'median_own_count': sorted(counts[group] for group in groups)[len(groups) // 2],
            }
        return {'baseline_generation': generation, 'graph_recordings': len(graph['keys']),
                'groups': len(groups), 'lanes': lanes,
                'elapsed_seconds': round(time.perf_counter() - started, 2)}


if __name__ == '__main__':
    print(json.dumps(inspect(), sort_keys=True))
