"""Inspect current musical evidence on a frozen library snapshot.

Run with the local library manager's private workspace. Results are diagnostic;
this does not publish profiles or alter the library.
"""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import random

import numpy as np

from yt_playlist.composition.store import Store
from yt_playlist.rec import group_similarity, musical_profiles
from yt_playlist.repos import group_neighbor_inputs


def inspect():
    store = Store(Path('/library/state.db'))
    with closing(store.conn), store.read_view(preparation=True, seconds=None) as reader:
        counts = Counter()
        examples, recordings = [], []
        corpus = reader.taste_groups.corpus()
        keys = [key for key, payload in corpus if payload['library'] is not None]
        source_inputs = reader.musical_profiles.library_recording_inputs()
        # This diagnostic compares saved and rebuilt profiles. Live grooming
        # deliberately skips these saved profiles because it does not use them.
        saved = {}
        for profiles in reader.musical_profiles.base_profile_pages(keys):
            saved.update(profiles)
        axes = reader.genres.feature_axes({payload['library']['genre'] for _, payload in corpus
                                          if payload['library'] is not None})
        for key, payload in corpus:
            features = payload['library']
            if features is None:
                continue
            old = group_similarity.recording(key, features, saved.get(key), genre_axes=axes)
            native, overrides, truncated = source_inputs[key]
            current_sources = [musical_profiles.source_profile(source) for source in native]
            genre = overrides.get('genre') if 'genre' in overrides else features.get('genre')
            current_profile = musical_profiles.resolve(current_sources, overrides=overrides, genre=genre)
            current = group_similarity.recording(key, features, current_profile, genre_axes=axes)
            recordings.append(current)
            counts['recordings'] += 1
            counts['old_independent'] += any(old.support)
            counts['replayed_independent'] += any(current.support)
            counts['truncated_sources'] += truncated
            counts['source_profiles'] += len(native)
            for name, weight in zip(group_similarity.DIMENSIONS, current.support):
                if weight:
                    counts['dimension:' + name] += 1
            if any(current.support) and len(examples) < 24:
                examples.append({'key': key, 'genre': current.genre,
                                 'support': dict(zip(group_similarity.DIMENSIONS, current.support))})
        library, artist, titles = group_neighbor_inputs.likeness_replay_catalog(reader.conn)
        counts['out_of_scope_prepared'] = sum(row.key not in library for row in recordings)
        recordings = [row for row in recordings if row.key in library]
        counts['scoped_recordings'] = len(recordings)
        albums, playlists = defaultdict(set), defaultdict(set)
        for group, key in reader.rec_evidence.repository.album_memberships():
            if key in library:
                albums[key].add(group)
        for group, key in reader.rec_evidence.repository.playlist_memberships(
                excluded=reader.rec_evidence._excluded_playlists()):
            if key in library:
                playlists[key].add(group)
        counts['max_albums_per_recording'] = max(map(len, albums.values()), default=0)
        counts['max_playlists_per_recording'] = max(map(len, playlists.values()), default=0)
        album_sizes = Counter(group for groups in albums.values() for group in groups)
        counts['largest_album_membership'] = max(album_sizes.values(), default=0)
        counts['albums_over_50_recordings'] = sum(size > 50 for size in album_sizes.values())
        measured = group_neighbor_inputs.measured_vibe_fits(reader.conn, library.values())
        counts['recordings_with_direct_vibes'] = len(measured)
        stats = evaluate(recordings, artist, albums, playlists, library, measured, titles)
    return {'counts': dict(counts), 'examples': examples, 'pairs': stats}


def quantiles(values):
    if len(values) == 0:
        return None
    return [round(float(x), 3) for x in np.quantile(values, (0, .1, .25, .5, .75, .9, 1))]


def evaluate(rows, artist, albums, playlists, library, measured, titles):
    metric = group_similarity.Similarity(rows)
    evidence = [group_similarity.likeness_recording(row, artist=artist.get(row.key),
                albums=albums[row.key], playlists=playlists[row.key],
                vibe_fits=measured.get(library.get(row.key), {})) for row in rows]
    rng = random.Random(1742)
    postings = defaultdict(list)
    for index, row in enumerate(rows):
        if row.genre:
            postings['genre', row.genre].append(index)
        if artist.get(row.key):
            postings['artist', artist[row.key]].append(index)
        for category, groups in (('album', albums[row.key]), ('playlist', playlists[row.key])):
            for group in groups:
                postings[category, group].append(index)
    pairs = {tuple(sorted(rng.sample(range(len(rows)), 2))) for _ in range(8192)}
    pairs.update((i, i) for i in rng.sample(range(len(rows)), 256))
    for bucket in postings.values():
        if len(bucket) > 1:
            for _ in range(min(len(bucket), 64)):
                pairs.add(tuple(sorted(rng.sample(bucket, 2))))
    # Adjacent scalar measurements introduce plausible cross-style sound pairs
    # without scanning every pair in the 1,718-recording sound subset.
    for dimension in range(len(group_similarity.DIMENSIONS)):
        admitted = np.flatnonzero(metric.support[:, dimension] > 0)
        ordered = admitted[np.argsort(metric.values[admitted, dimension])]
        for place, row in enumerate(ordered):
            for neighbor in ordered[place + 1:place + 4]:
                pairs.add(tuple(sorted((int(row), int(neighbor)))))
    ordered_pairs = sorted(pairs)
    left, right = (np.asarray(group, dtype=int) for group in zip(*ordered_pairs))
    scores, supports = metric.pairs(left, right)
    proposals = [group_similarity.likeness_pair(evidence[a], evidence[b]) for a, b in ordered_pairs]
    new_scores = np.asarray([proposal.score for proposal in proposals])
    new_supports = np.asarray([proposal.support for proposal in proposals])
    shared = np.minimum(metric.support[left], metric.support[right])
    gap = np.abs(metric.values[left] - metric.values[right])
    strata = defaultdict(list)
    for position, (a, b) in enumerate(ordered_pairs):
        first, second = rows[a], rows[b]
        channel_support = sum(max(shared[position, group_similarity.DIMENSIONS.index(name)] for name in channel)
                              for channel in group_similarity.CHANNELS)
        mean_gap = float((shared[position] * gap[position]).sum() / max(shared[position].sum(), 1e-9))
        if a == b:
            strata['exact_recording'].append(position)
            continue
        if first.genre and first.genre == second.genre:
            strata['same_genre_sound' if channel_support else 'same_genre_no_sound'].append(position)
            if channel_support >= 1.2:
                strata['same_genre_similar_sound' if mean_gap < .18 else 'same_genre_conflicting_sound'].append(position)
        elif first.genre and second.genre and channel_support >= 1.2:
            strata['different_genre_similar_sound' if mean_gap < .18 else 'different_genre_conflicting_sound'].append(position)
        if artist.get(first.key) and artist[first.key] == artist.get(second.key):
            strata['same_artist'].append(position)
        if albums[first.key] & albums[second.key]:
            strata['same_album'].append(position)
        if playlists[first.key] & playlists[second.key]:
            strata['same_playlist'].append(position)
        if measured.get(library.get(first.key), {}).keys() & measured.get(library.get(second.key), {}).keys():
            strata['shared_historical_measured_vibe'].append(position)
    examples = {}
    for name, indices in strata.items():
        order = sorted(indices, key=lambda index: new_scores[index])
        chosen = [order[len(order) // 2], order[-1]] if order else []
        examples[name] = [{'left': (*titles.get(rows[ordered_pairs[index][0]].key, ('', '')),
                                     rows[ordered_pairs[index][0]].genre),
                           'right': (*titles.get(rows[ordered_pairs[index][1]].key, ('', '')),
                                      rows[ordered_pairs[index][1]].genre),
                           'score': round(float(new_scores[index]), 3),
                           'support': round(float(new_supports[index]), 3),
                           'evidence': proposals[index].evidence} for index in chosen]
    return {'sample_size': len(ordered_pairs), 'seed': 1742, 'examples': examples,
            'strata': {name: {'n': len(indices), 'old_score': quantiles(scores[indices]),
                              'old_support': quantiles(supports[indices]),
                              'old_perfect': int(np.sum(scores[indices] == 1)),
                              'new_score': quantiles(new_scores[indices]),
                              'new_support': quantiles(new_supports[indices]),
                              'new_perfect': int(np.sum(new_scores[indices] == 1))}
                       for name, indices in sorted(strata.items())}}


if __name__ == '__main__':
    result = inspect()
    Path('/reports/replayed-evidence.json').write_text(json.dumps(result, indent=2))
    print(json.dumps({'counts': result['counts'], 'strata': result['pairs']['strata']}, indent=2))
