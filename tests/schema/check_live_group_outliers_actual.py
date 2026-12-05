"""Inspect unsupported group memberships on a private actual-library image."""

from collections import Counter, defaultdict
from contextlib import closing
import json
import statistics

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.rec import group_graph, group_similarity
from yt_playlist.repos import live_group_queries


def test_group_members_without_intragroup_neighbors():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        with store.read_view() as reader:
            evidence, library = group_graph._evidence(reader)
            definitions = {row['id']: row for row in live_group_queries.definitions(reader.conn)}
            memberships = list(reader.conn.execute('''
                SELECT recording_id, group_id, groomed_input_digest IS NOT NULL
                FROM group_members WHERE group_id IS NOT NULL'''))
            edges = list(reader.conn.execute('''
                SELECT recording_a_id, recording_b_id, likeness
                FROM recording_neighbor_edges'''))
        by_id = {library[row.sound.key][0]: row for row in evidence}
        members = defaultdict(list)
        for recording_id, group_id, groomed in memberships:
            if recording_id in by_id:
                members[group_id].append((recording_id, bool(groomed)))
        assigned = {recording_id: group_id for recording_id, group_id, _ in memberships}
        within = set()
        crossing = defaultdict(list)
        for left, right, score in edges:
            if assigned.get(left) == assigned.get(right):
                within.update((left, right))
            else:
                crossing[left].append((right, score))
                crossing[right].append((left, score))
        candidates = [(recording_id, group_id) for group_id, rows in members.items()
                      if len(rows) > 1 for recording_id, groomed in rows
                      if groomed and recording_id not in within]
        by_group = Counter(group_id for _, group_id in candidates)
        diagnostics = []
        chosen = sorted(candidates, key=lambda item: (item[1], item[0]))
        for recording_id, group_id in chosen:
            source = by_id[recording_id]
            peers = [other for other, _ in members[group_id] if other != recording_id]
            audio_peers = sum(any(weight > 0 for weight in by_id[other].sound.support)
                              or bool(by_id[other].measured_vibes) for other in peers)
            home = [group_similarity.likeness_pair(source, by_id[other])
                    for other in peers]
            audible_home = [score.score for score in home
                            if score.support > 0 and
                            {'independent_sound', 'measured_vibe'} & set(score.evidence)]
            cross = [(other, group_similarity.likeness_pair(source, by_id[other]))
                     for other, _ in crossing[recording_id] if other in by_id]
            audible_cross = [(other, score.score) for other, score in cross
                             if score.support > 0 and
                             {'independent_sound', 'measured_vibe'} & set(score.evidence)]
            best_cross = max(audible_cross, key=lambda item: item[1], default=None)
            strongest_cross = best_cross[1] if best_cross else None
            diagnostics.append({
                'recording_id': recording_id,
                'recording_key': source.sound.key,
                'group_id': group_id,
                'group_name': definitions.get(group_id, {}).get('name'),
                'group_size': len(members[group_id]),
                'genre': source.sound.genre,
                'has_independent_audio': (any(weight > 0 for weight in source.sound.support)
                                          or bool(source.measured_vibes)),
                'group_peers': len(peers),
                'independent_audio_peers': audio_peers,
                'supported_audio_peers': len(audible_home),
                'median_home_audio': round(statistics.median(audible_home), 3)
                                     if audible_home else None,
                'strongest_cross_edge': round(strongest_cross, 3)
                                        if strongest_cross is not None else None,
                'best_cross_group': definitions.get(assigned.get(best_cross[0]), {}).get('name')
                                    if best_cross else None,
                'best_cross_recording': by_id[best_cross[0]].sound.key if best_cross else None,
                'crossing_edges': len(cross),
                'supported_crossing_edges': len(audible_cross),
            })
        compared = [item for item in diagnostics
                    if item['median_home_audio'] is not None
                    and item['strongest_cross_edge'] is not None]
        report = {
            'evidence_recordings': len(evidence),
            'groomed_multi_without_within_edge': len(candidates),
            'has_independent_audio': sum(item['has_independent_audio'] for item in diagnostics),
            'no_supported_home_audio_peers': sum(item['supported_audio_peers'] == 0
                                                 for item in diagnostics),
            'independent_audio_without_supported_home_audio_peers': sum(
                item['has_independent_audio'] and item['supported_audio_peers'] == 0
                for item in diagnostics),
            'independent_audio_without_any_audio_peer': sum(
                item['has_independent_audio'] and item['independent_audio_peers'] == 0
                for item in diagnostics),
            'home_and_cross_comparable': len(compared),
            'stronger_cross_than_home_median': sum(
                item['strongest_cross_edge'] > item['median_home_audio']
                for item in compared),
            'cross_exceeds_home_by_point_one': sum(
                item['strongest_cross_edge'] > item['median_home_audio'] + .1
                for item in compared),
            'top_affected_groups': [
                {'group_id': group_id,
                 'name': definitions.get(group_id, {}).get('name'),
                 'size': len(members[group_id]), 'affected': count}
                for group_id, count in by_group.most_common(15)],
            'largest_supported_cross_gaps': sorted(
                (item for item in compared if item['strongest_cross_edge']
                 > item['median_home_audio'] + .1),
                key=lambda item: item['strongest_cross_edge'] - item['median_home_audio'],
                reverse=True)[:12],
            'audio_unmatched_with_peers': [
                item for item in diagnostics if item['has_independent_audio']
                and item['supported_audio_peers'] == 0
                and item['independent_audio_peers'] > 0][:12],
            'sample': diagnostics,
        }
        report_file('group-outliers.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps({key: value for key, value in report.items() if key != 'sample'},
                         sort_keys=True))
        assert evidence
