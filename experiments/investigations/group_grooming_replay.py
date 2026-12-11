"""Inspect independent sound support for possible local group moves."""
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import random
import statistics
import time

from yt_playlist.composition.store import Store
from yt_playlist.rec import group_fission, group_graph, group_grooming, group_neighbors, group_similarity
from yt_playlist.repos import group_neighbor_inputs


def inspect():
    store = Store(Path('/library/state.db'))
    with closing(store.conn), store.read_view(preparation=True, seconds=None) as reader:
        loaded_at = time.perf_counter()
        evidence, _library = group_graph._evidence(reader)
        membership = group_neighbor_inputs.current_membership(reader.conn)
        graph = group_neighbors.build(evidence, membership)
        head = reader.taste_groups.head()
        labels = {group['group_id']: group['name'] for group in head['groups']} if head else {}
        inspect_keys = {'@recording:10376|gusgus', '@recording:1444|daft punk',
                        '@recording:1435|orbital', '@recording:2940|roisin murphy'}
        inspected = {}
        rows = {row.sound.key: row for row in evidence}
        ordered = [rows[key] for key in graph['keys']]
        score_cache = {}

        def link_scores_for(place):
            if place not in score_cache:
                score_cache[place] = {other: group_similarity.likeness_pair(
                    ordered[place], ordered[other]) for other, _score, _support
                    in graph['neighbors'][place]}
            return score_cache[place]

        sizes = Counter(membership.values())
        group_positions = defaultdict(list)
        for place, key in enumerate(graph['keys']):
            if group := membership.get(key):
                group_positions[group].append(place)
        sound_edges, crossing_sound, potential, strict, diverse, hysteresis, placements = 0, 0, [], [], [], [], []
        placement_checks = []
        selected_moves = []
        fissions = []
        for index, links in enumerate(graph['neighbors']):
            own = membership.get(graph['keys'][index])
            if own is None:
                continue
            by_group = defaultdict(list)
            all_group = defaultdict(list)
            scored_neighbors = []
            link_scores = link_scores_for(index)
            for other, _score, _support in links:
                pair = link_scores[other]
                if graph['keys'][index] in inspect_keys:
                    inspected.setdefault(graph['keys'][index], []).append((
                        graph['keys'][other], labels.get(membership.get(graph['keys'][other])),
                        round(pair.score, 3), round(pair.support, 3), pair.evidence))
                group = membership.get(graph['keys'][other])
                scored_neighbors.append(group_grooming.NeighborEvidence(group, ordered[other].artist, pair))
                if group is not None and pair.support > 0:
                    all_group[group].append(pair)
                if not {'independent_sound', 'measured_vibe'} & set(pair.evidence):
                    continue
                sound_edges += 1
                if group is None:
                    continue
                crossing_sound += group != own
                by_group[group].append((pair, ordered[other].artist))
            # Two distinct audio-backed neighbors avoid treating one strong
            # artist or album relation as proof of a better musical cluster.
            if not (choices := {group: sorted((pair for pair, _artist in pairs), key=lambda pair: pair.score,
                                            reverse=True)[:3]
                               for group, pairs in by_group.items() if len(pairs) >= 2}):
                continue
            fits = {group: sum(pair.score * pair.support for pair in pairs)
                    / sum(pair.support for pair in pairs) for group, pairs in choices.items()}
            alternatives = [(group, fit) for group, fit in fits.items() if group != own]
            if alternatives:
                target, fit = max(alternatives, key=lambda item: (item[1], -sizes[item[0]]))
                if fit > fits.get(own, 0) + .05:
                    potential.append((graph['keys'][index], own, target,
                                      round(fits.get(own, 0), 3), round(fit, 3)))
                # A target whose two weakest leading links beat the strongest
                # sound-backed link at home is a stricter move candidate. This
                # is a probe of musical separation, not a production rule.
                strongest_home = max((pair.score for pair, _artist in by_group.get(own, ())), default=0)
                target_top = choices.get(target, ())
                if len(target_top) >= 2 and target_top[1].score > strongest_home:
                    strict.append((graph['keys'][index], own, target,
                                   round(strongest_home, 3), round(target_top[1].score, 3)))
                # The published group already has useful style and artist
                # evidence even where no current-version sound pair exists.
                # Compare against it, and avoid counting two tracks from one
                # artist as two independent destination confirmations.
                independent = {}
                for pair, artist in sorted(by_group.get(target, ()), key=lambda item: -item[0].score):
                    if artist is not None:
                        independent.setdefault(artist, pair)
                home_all = max((pair.score for pair in all_group.get(own, ())), default=0)
                distinct = sorted(independent.values(), key=lambda pair: -pair.score)
                if len(distinct) >= 2 and distinct[1].score > home_all:
                    diverse.append((graph['keys'][index], own, target,
                                    round(home_all, 3), round(distinct[1].score, 3)))
                    if distinct[1].score > home_all + .03:
                        hysteresis.append((graph['keys'][index], own, target,
                                           round(home_all, 3), round(distinct[1].score, 3)))
            proposal = group_grooming.propose_placement(own, scored_neighbors, sizes)
            if proposed_split := group_fission.propose(
                    ordered, index, own, group_positions):
                fissions.append((graph['keys'][index], own,
                                 tuple(graph['keys'][place] for place in proposed_split.positions)))
            if proposal is not None:
                placements.append((graph['keys'][index], own, proposal.group,
                                   round(proposal.home_strength, 3),
                                   round(proposal.destination_strength, 3)))
                linked = {other for other, _score, _support in links}
                placement_checks.append(group_grooming.check_placement(
                    ordered, index, own, proposal, group_positions, linked))
                selected = group_grooming.select_placement(
                    ordered, index, own, scored_neighbors, sizes, group_positions, linked)
                if selected is not None:
                    selected_moves.append((graph['keys'][index], own, selected[0].group,
                                           selected[1].destination_fit))
        positions = {key: place for place, key in enumerate(graph['keys'])}
        holdout = []
        for key, own, target, _old, _new in placements:
            source = positions[key]
            linked = {source, *(other for other, _score, _support in graph['neighbors'][source])}
            strengths = {}
            for group in (own, target):
                candidates = [other for other in group_positions[group] if other not in linked]
                seed = int.from_bytes(sha256((key + group).encode()).digest()[:8], 'big')
                sampled = random.Random(seed).sample(candidates, min(32, len(candidates)))
                by_artist = {}
                for other in sampled:
                    pair = group_similarity.likeness_pair(ordered[source], ordered[other])
                    artist = ordered[other].artist
                    if (artist is not None and pair.support > 0
                            and {'independent_sound', 'measured_vibe'} & set(pair.evidence)):
                        by_artist[artist] = max(by_artist.get(artist, 0.), pair.score)
                if len(by_artist) >= 2:
                    strengths[group] = statistics.mean(sorted(by_artist.values(), reverse=True)[:3])
            if own in strengths and target in strengths:
                holdout.append((key, strengths[target] - strengths[own]))
        proposed_by_key = {key: target for key, _own, target, _old, _new in placements}
        selected_move_keys = {key for key, _own, _target, _fit in selected_moves}
        unrepresented = [candidate for candidate in fissions
                         if not selected_move_keys.intersection(candidate[2])]
        occupied = set()
        disjoint = []
        for candidate in sorted(unrepresented, key=lambda item: (-sizes[item[1]], item[0])):
            cohort = set(candidate[2])
            if not cohort & occupied:
                disjoint.append(candidate)
                occupied.update(cohort)
        return {'recordings': len(ordered), 'groups': len(sizes),
                'directed_audio_edges': sound_edges,
                'directed_crossing_audio_edges': crossing_sound,
                'potential_moves_at_005_margin': len(potential),
                'strict_separation_moves': len(strict),
                'diverse_artist_moves': len(diverse),
                'hysteresis_moves': len(hysteresis),
                'placement_proposals': len(placements),
                'placement_check_reasons': dict(Counter(check.reason for check in placement_checks)),
                'placement_check_accepted': sum(check.accepted for check in placement_checks),
                'selected_moves': len(selected_moves),
                'new_group_proposals': len(fissions),
                'new_group_unrepresented_proposals': len(unrepresented),
                'disjoint_new_group_proposals': len(disjoint),
                'new_group_examples': [
                    (key, labels.get(own, own), cohort)
                    for key, own, cohort in fissions[:12]],
                'selected_alternative_destinations': sum(
                    target != proposed_by_key[key] for key, _own, target, _fit in selected_moves),
                'selected_move_examples': [
                    (key, labels.get(own, own), labels.get(target, target), round(fit, 3))
                    for key, own, target, fit in selected_moves[:24]],
                'placement_check_examples': [
                    (key, labels.get(own, own), labels.get(target, target),
                     check.reason, round(check.current_fit, 3) if check.current_fit is not None else None,
                     round(check.destination_fit, 3) if check.destination_fit is not None else None)
                    for (key, own, target, _old, _new), check in zip(placements, placement_checks)
                    if check.accepted][:24],
                'holdout_comparable': len(holdout),
                'holdout_target_better': sum(delta > 0 for _key, delta in holdout),
                'holdout_median_delta': (round(statistics.median(delta for _key, delta in holdout), 3)
                                         if holdout else None),
                'strict_examples': [(key, labels.get(own, own), labels.get(target, target), old, new)
                                    for key, own, target, old, new in strict[:24]],
                'diverse_examples': [(key, labels.get(own, own), labels.get(target, target), old, new)
                                     for key, own, target, old, new in diverse[:24]],
                'placement_examples': [(key, labels.get(own, own), labels.get(target, target), old, new)
                                       for key, own, target, old, new in placements[:24]],
                'inspected_neighbors': inspected,
                'example_moves': potential[:12],
                'source_group_sizes': sorted((sizes[own] for _key, own, _target, _old, _new in potential))[:12],
                'median_source_group_size': statistics.median(
                    (sizes[own] for _key, own, _target, _old, _new in potential)) if potential else None,
                'elapsed_seconds': round(time.perf_counter() - loaded_at, 2)}


if __name__ == '__main__':
    print(json.dumps(inspect(), sort_keys=True))
