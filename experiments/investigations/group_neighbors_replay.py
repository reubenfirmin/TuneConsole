"""Measure bounded neighbor retrieval on a frozen actual-library snapshot."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import random
import resource
import statistics
import time

from yt_playlist.composition.store import Store
from yt_playlist.rec import group_neighbors, group_similarity, musical_profiles
from yt_playlist.repos import group_neighbor_inputs, recording_neighbor_edges


def component_sizes(neighbors):
    unseen = set(range(len(neighbors)))
    sizes = []
    while unseen:
        pending = [unseen.pop()]
        size = 0
        while pending:
            node = pending.pop()
            size += 1
            for target, _score, _support in neighbors[node]:
                if target in unseen:
                    unseen.remove(target)
                    pending.append(target)
        sizes.append(size)
    return sorted(sizes, reverse=True)


def inspect():
    store = Store(Path('/library/state.db'))
    with closing(store.conn), store.read_view(preparation=True, seconds=None) as reader:
        started = time.perf_counter()
        rows, previous_sound = [], 0
        corpus = reader.taste_groups.corpus()
        keys = [key for key, payload in corpus if payload['library'] is not None]
        sources = reader.musical_profiles.library_recording_inputs()
        # Saved profiles are used only by this comparison, not live grooming.
        saved = {}
        for profiles in reader.musical_profiles.base_profile_pages(keys):
            saved.update(profiles)
        axes = reader.genres.feature_axes({payload['library']['genre'] for _, payload in corpus
                                          if payload['library'] is not None})
        for key, payload in corpus:
            features = payload['library']
            if features is None:
                continue
            previous_sound += any(group_similarity.recording(key, features, saved.get(key),
                                  genre_axes=axes).support)
            native, overrides, _truncated = sources[key]
            profile = musical_profiles.resolve(
                [musical_profiles.source_profile(source) for source in native],
                overrides=overrides,
                genre=overrides.get('genre', features.get('genre')))
            rows.append(group_similarity.recording(key, features, profile, genre_axes=axes))
        library = group_neighbor_inputs.library_identity_artists(reader.conn)
        rows = [row for row in rows if row.key in library]
        artist = {key: value[1] for key, value in library.items()}
        measured = group_neighbor_inputs.measured_vibe_fits(
            reader.conn, [recording_id for recording_id, _artist in library.values()])
        albums, playlists = defaultdict(set), defaultdict(set)
        for album, key in reader.rec_evidence.repository.album_memberships():
            if key in library:
                albums[key].add(album)
        for playlist, key in reader.rec_evidence.repository.playlist_memberships(
                excluded=reader.rec_evidence._excluded_playlists()):
            if key in library:
                playlists[key].add(playlist)
        evidence = [group_similarity.likeness_recording(row, artist=artist.get(row.key),
                    albums=albums[row.key], playlists=playlists[row.key],
                    vibe_fits=measured.get(library[row.key][0])) for row in rows]
        membership = group_neighbor_inputs.current_membership(reader.conn)
        loaded = time.perf_counter()
        graph = group_neighbors.build(evidence, membership)
        built = time.perf_counter()
        keys = graph['keys']
        by_key = {row.sound.key: row for row in evidence}
        ordered = [by_key[key] for key in keys]
        sizes = Counter(membership.values())
        groups = sorted(sizes, key=lambda group: (sizes[group], group))
        rng = random.Random(1743)
        crossings = defaultdict(list)
        for left, right, score, support in graph['edges']:
            left_group, right_group = membership.get(keys[left]), membership.get(keys[right])
            if left_group is not None and right_group is not None and left_group != right_group:
                crossings[left_group].append((score, support))
                crossings[right_group].append((score, support))
        few_crossings = set(sorted(sizes, key=lambda group: (len(crossings[group]), group))
                            [:max(1, len(sizes) // 10)])
        # The old exact-zero filter was empty on this library. Rank by available
        # evidence instead so the low-coverage probe always reflects real rows.
        low_metadata = sorted(range(len(ordered)), key=lambda index: (
            sum(value > 0 for value in ordered[index].sound.support),
            int(bool(ordered[index].artist)),
            len(ordered[index].albums) + len(ordered[index].playlists), keys[index]))
        strata = {
            'small_groups': [index for index, key in enumerate(keys)
                             if membership.get(key) in set(groups[:max(1, len(groups) // 10)])],
            'large_groups': [index for index, key in enumerate(keys)
                             if membership.get(key) in set(groups[-max(1, len(groups) // 10):])],
            'sparse_metadata': low_metadata[:max(8, len(ordered) // 10)],
            'new_sound': [index for index, row in enumerate(ordered) if any(row.sound.support)],
            'few_crossings': [index for index, key in enumerate(keys)
                              if membership.get(key) in few_crossings],
        }
        recalls = {}
        for name, population in strata.items():
            sample = rng.sample(population, min(8, len(population)))
            scores = []
            for index in sample:
                scored = sorted((group_similarity.likeness_pair(ordered[index], other).score
                                 for other_index, other in enumerate(ordered) if other_index != index), reverse=True)
                retained = sorted((score / 1000 for _other, score, _support in graph['neighbors'][index]),
                                  reverse=True)
                if scored:
                    scores.append({'best_regret': round(scored[0] - (retained[0] if retained else 0), 3),
                                   'top8_threshold': round(scored[min(7, len(scored) - 1)], 3),
                                   'retained_above_threshold': sum(score + .0005 >= scored[min(7, len(scored) - 1)]
                                                                   for score in retained)})
            recalls[name] = scores
        serialized = json.dumps({'keys': keys, 'edges': graph['edges']}, separators=(',', ':')).encode()
        storage_bytes = recording_neighbor_edges.measured_storage_bytes((
            min(library[keys[left]][0], library[keys[right]][0]),
            max(library[keys[left]][0], library[keys[right]][0]),
            score / 1000, support / 1000)
            for left, right, score, support in graph['edges'])
        pair_count = len(graph['edges'])
        crossing_pairs = [(score, support) for left, right, score, support in graph['edges']
                          if membership.get(keys[left]) != membership.get(keys[right])]
        components = component_sizes(graph['neighbors'])
        isolated = [index for index, links in enumerate(graph['neighbors']) if not links]
        measured_without_provider_sound = [index for index, row in enumerate(ordered)
                                           if row.measured_vibes and not any(row.sound.support)
                                           and not row.sound.genre]
        regression_key = '@recording:5423|violent doll'
        regression_index = keys.index(regression_key) if regression_key in keys else None
        examples = sorted(isolated, key=lambda index: (
            -int(bool(ordered[index].sound.genre)),
            -int(bool(ordered[index].artist)),
            -len(ordered[index].albums) - len(ordered[index].playlists), keys[index]))[:3]
        descriptions = group_neighbor_inputs.recording_descriptions(reader.conn,
                                                                     [keys[index] for index in examples])
        isolated_examples = []
        for index in examples:
            supported = [(other_index, score) for other_index, other in enumerate(ordered)
                         if other_index != index
                         for score in (group_similarity.likeness_pair(ordered[index], other),)
                         if score.support > 0]
            supported.sort(key=lambda item: (-item[1].score, -item[1].support, keys[item[0]]))
            best = supported[0] if supported else None
            isolated_examples.append({
                'key': keys[index], **descriptions.get(keys[index], {}),
                'recognized_genre': ordered[index].sound.genre,
                'sound_dimensions': sum(value > 0 for value in ordered[index].sound.support),
                'artist_credit_id': ordered[index].artist,
                'album_count': len(ordered[index].albums),
                'playlist_count': len(ordered[index].playlists),
                'supported_pairs_in_full_catalog': len(supported),
                'best_supported_pair': (None if best is None else {
                    'key': keys[best[0]], 'score': best[1].score,
                    'support': best[1].support, 'signals': best[1].evidence}),
            })
        weak = sum(1 for _left, _right, score, support in graph['edges']
                   if score < 520 or support < 500)
        boundary = sorted(((group, len(crossings[group]),
                            max(crossings[group], default=(0, 0))) for group in sizes),
                          key=lambda item: (item[1], item[0]))
        return {'library': len(library), 'graph_recordings': len(keys),
                'previous_sound_recordings': previous_sound,
                'replayed_sound_recordings': sum(any(row.sound.support) for row in ordered),
                'measured_vibe_recordings': sum(bool(row.measured_vibes) for row in ordered),
                'groups': len(sizes), 'group_sizes': {'smallest': min(sizes.values(), default=0),
                    'largest': max(sizes.values(), default=0)},
                'retrieved_candidates': graph['candidate_count'],
                'candidates_per_recording': round(graph['candidate_count'] / max(1, len(keys)), 1),
                'retained_edges': pair_count, 'crossing_edges': len(crossing_pairs),
                'crossing_median': {'score': statistics.median(score for score, _support in crossing_pairs) / 1000,
                                    'support': statistics.median(support for _score, support in crossing_pairs) / 1000}
                                   if crossing_pairs else None,
                'components': {'count': len(components), 'largest': components[0] if components else 0,
                               'isolated': sum(size == 1 for size in components)},
                'measured_without_provider_sound': {
                    'recordings': len(measured_without_provider_sound),
                    'with_neighbors': sum(bool(graph['neighbors'][index])
                                          for index in measured_without_provider_sound)},
                'regression_example': (None if regression_index is None else {
                    'key': regression_key,
                    'neighbors': [(keys[other], score / 1000, support / 1000)
                                  for other, score, support in graph['neighbors'][regression_index][:3]]}),
                'isolated_examples': isolated_examples,
                'weak_or_low_support_neighbors': weak,
                'few_crossing_groups': [{'group': group, 'crossings': count,
                                         'best_score': best[0] / 1000,
                                         'best_support': best[1] / 1000}
                                        for group, count, best in boundary[:12]],
                'zero_crossing_groups': sum(count == 0 for _group, count, _best in boundary),
                'serialized_bytes': len(serialized),
                'sqlite_graph_bytes': storage_bytes,
                'elapsed_seconds': {'load': round(loaded - started, 2),
                    'build': round(built - loaded, 2), 'recall': round(time.perf_counter() - built, 2)},
                'peak_rss_kb': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                'recall_probe': recalls}


if __name__ == '__main__':
    print(json.dumps(inspect(), sort_keys=True))
