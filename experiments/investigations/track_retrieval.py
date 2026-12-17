"""Hold out all playlists and compare three-song queries with and without listening days."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean

import numpy as np
from threadpoolctl import threadpool_limits

from yt_playlist.rec import cluster_ranking, embedding_training, embedding_vectors, rec_params
from .recommendation_library import snapshot


def fit(baskets, dim):
    keys, matrix = embedding_training.build_vectors_from_baskets(baskets, dim=dim)
    # A row with no PPMI evidence cannot answer a cosine query.
    present = np.flatnonzero(np.linalg.norm(matrix, axis=1))
    keys = [keys[i] for i in present]
    return embedding_vectors.VectorSpace(keys, matrix[present], {key: i for i, key in enumerate(keys)})


def hits_at_20(ranked, targets):
    """Share credit at the boundary instead of rewarding identity sort order."""
    if len(ranked) <= 20:
        return len(targets.intersection(key for key, _ in ranked))
    cutoff = ranked[19][1]
    above = {key for key, score in ranked[:20] if score > cutoff}
    tied = {key for key, score in ranked if score == cutoff}
    return len(above & targets) + (20 - len(above)) * len(tied & targets) / len(tied)


def compare(groups, dim, content, blend, spread):
    music = groups.albums + groups.artists + groups.content
    without_days = fit(music, dim)
    with_days = fit(music + groups.listening_days, dim)
    common = with_days.index.keys() & without_days.index.keys()
    queries = []
    rng = np.random.default_rng(20261216)
    playlists = {tuple(sorted(common.intersection(group))) for group in groups.playlists}
    for group in sorted(playlists):
        if len(group) >= 5:
            available = list(group)
            rng.shuffle(available)
            queries.append((available[:3], set(available[3:])))
    if not queries:
        raise ValueError('No held-out playlists have five recordings in both fits')

    def hits(space, seeds, targets, *, blended):
        ranked = cluster_ranking.expand_spaces(space, content, seeds, allow=common,
            topn=len(common), w=blend if blended else 0., fanout=spread)
        return hits_at_20(ranked, targets)

    results = {}
    for name, space in [('without_days', without_days), ('with_days', with_days)]:
        results[name] = dict(vectors=len(space.keys), **{
            label: mean(hits(space, seeds, targets, blended=blended) for seeds, targets in queries)
            for label, blended in [('svd', False), ('cluster', True)]})
    fingerprint = [embedding_training.canonical_baskets(source) for source in groups]
    return dict(inputs=sha256(json.dumps(fingerprint).encode()).hexdigest(), dimensions=dim,
                playlists=len(groups.playlists), days=len(groups.listening_days),
                queries=len(queries), common=len(common), blend=blend, spread=spread, **results)


def run(database):
    with snapshot(database) as reader:
        groups = reader.rec_evidence.relationship_baskets()
        eligible = reader.rec_evidence.eligible_keys()
        content = embedding_vectors.load_content_vectors(reader)
        published = embedding_vectors.load_vectors(reader)
        blend = rec_params.get_param(reader, 'cluster_content_weight')
        spread = rec_params.get_param(reader, 'cluster_seed_spread')
    coverage = dict(eligible=len(eligible), published=len(eligible.intersection(published.index)),
                    content=len(eligible.intersection(content.index)),
                    both=len(eligible.intersection(content.index, published.index)))
    with threadpool_limits(limits=1):
        return dict(coverage=coverage, **compare(groups, 128, content, blend, spread))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    print(json.dumps(run(parser.parse_args().database), indent=2))
