"""Replay the final On Air tier with a deliberate-seed prior on identical candidates."""
import argparse
from collections import Counter
import json
from pathlib import Path
import random
from unittest.mock import patch

from yt_playlist.core.rec_model_policy import CHOICE_SUPPORT_SURFACE
from yt_playlist.core.listening_calendar import day_at
from yt_playlist.rec import radio_ranking
from yt_playlist.repos.recording_neighbor_edges import neighbors_many
from .recommendation_library import RadioCandidates, snapshot


def seeds_for(reader, now):
    after, likes, dislikes = [-1, -1], set(), set()
    while batch := reader.history.taste_rating_page(after, now, limit=512, active=True):
        for row in batch:
            (likes if row['status'] == 'LIKE' else dislikes).add(row['identity_key'])
        after = [batch[-1]['played_at'], batch[-1]['id']]
    choices = reader.rec_proposals.get_proposals(CHOICE_SUPPORT_SURFACE) or {}
    first, last = day_at(now - 30 * 86400, None), day_at(now, None)
    explicit = {key for key, days in choices.get('tracks', {}).items()
                if any(first < day <= last for day in days)}
    return (likes | explicit) - dislikes


def neighbors(reader, now):
    subjects = dict(reader.conn.execute(
        'SELECT id,identity_key FROM recordings WHERE redirect_recording_id IS NULL'))
    seeds = seeds_for(reader, now)
    graph = {}
    for edges in neighbors_many(reader.conn, [rid for rid, key in subjects.items() if key in seeds]).values():
        for rid, score, support in edges:
            if rid in subjects and score * support > 0:
                key = subjects[rid]
                graph[key] = max(graph.get(key, 0.), score * support)
    return graph, len(seeds)


def compare(reader, now, count):
    model = RadioCandidates(reader, now)
    graph, seeds = neighbors(reader, now)
    counters = Counter(seeds=seeds, neighbors=len(graph))
    original = radio_ranking.select_next
    results = []
    attempts = []

    def paired(eligible, history, **options):
        tier = {t['key'] for t in eligible}
        supported = tier.intersection(graph)
        state = options['rng'].getstate()
        chosen = original(eligible, history, **options)
        if not supported:
            attempts.append((chosen, chosen, tier, supported))
            return chosen
        rng = random.Random()
        rng.setstate(state)
        baseline = options['score']

        def alternate(t):
            # Change only the prior. Retain all rotation, steering and continuity terms.
            key = t['key']
            prior = model.prior.get(model.cluster_for(t), {}).get(key,
                t.get('_radio_catalog_score', model.catalog_scores.get(key, 0)))
            return baseline(t) + .2 * (graph.get(key, 0.) - prior)

        variant = original(eligible, history, **{**options, 'score': alternate, 'rng': rng})
        attempts.append((chosen, variant, tier, supported))
        return chosen

    try:
        with patch.object(radio_ranking, 'select_next', paired):
            for index, mode in enumerate(sorted(model.lazy_modes, key=str)):
                pool = model._initial_track_group_pool(mode)
                if len(pool) < 2:
                    continue
                model.rng.seed(57000 + index)
                attempts.clear()
                picked = model.next_track([pool[0]], current=pool[0])
                if picked:
                    # Rotation may reject one or more earlier choices. Keep the
                    # precise winning tier, including when a fallback is used.
                    accepted = [row for row in attempts if row[0] is picked]
                    if len(accepted) != 1:
                        counters['unresolved'] += 1
                        continue
                    chosen, variant, tier, supported = accepted[0]
                    counters['tried'] += len(attempts)
                    counters['tier_size'] += len(tier)
                    counters['tier_supported'] += len(supported)
                    counters['fallback'] += int(not supported)
                    results.append((chosen, variant))
                if len(results) >= count:
                    break
    finally:
        model.close()
    counters.update(paired=len(results), changed=sum(a['key'] != b['key'] for a, b in results),
                    changed_artist=sum(a['artist'] != b['artist'] for a, b in results))
    for i, name in enumerate(('current', 'graph')):
        counters[name + '_supported'] = sum(pair[i]['key'] in graph for pair in results)
        counters[name + '_artists'] = len({pair[i]['artist'] for pair in results})
    return counters


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--count', type=int, default=100)
    parser.add_argument('--now', type=float, required=True)
    args = parser.parse_args()
    with snapshot(args.database) as reader:
        print(json.dumps(compare(reader, args.now, args.count)))
