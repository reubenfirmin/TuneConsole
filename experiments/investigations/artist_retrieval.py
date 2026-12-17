"""Measure artist retrieval on held-out collections without personal scores."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean

import numpy as np
from threadpoolctl import threadpool_limits

from yt_playlist.rec import artist_model, embedding_training, embedding_vectors, rec_params
from .recommendation_library import snapshot
from .track_retrieval import hits_at_20


def fit(baskets):
    keys, matrix = artist_model.fit_artist_baskets(baskets)
    present = np.flatnonzero(np.linalg.norm(matrix, axis=1))
    keys = [keys[i] for i in present]
    return embedding_vectors.VectorSpace(keys, matrix[present], {key: i for i, key in enumerate(keys)})


def compare(playlists, music, days, content, weight):
    without = fit(music)
    with_days = fit(music + days)
    common = without.index.keys() & with_days.index.keys() & content.index.keys()
    lists = sorted({tuple(sorted(common.intersection(group))) for group in playlists})
    rng = np.random.default_rng(20261216)
    queries = []
    for group in lists:
        if len(group) >= 5:
            keys = list(group)
            rng.shuffle(keys)
            queries.append((set(keys[:3]), set(keys[3:])))
    if not queries:
        raise ValueError('No held-out playlists have five artists in all three spaces')

    def evaluate(collab, fraction):
        excluded = (set(collab.index) | set(content.index)) - common
        hits = []
        for seeds, targets in queries:
            rows = artist_model.rank_neighbors(seeds, collab, content, (), (), content_weight=fraction,
                edge_weight=0., youtube_weight=0., provider_scale=0., excluded=excluded)
            hits.append(hits_at_20([(row.key, row.score) for row in rows], targets))
        return mean(hits)

    inputs = [embedding_training.canonical_baskets(source) for source in (playlists, music, days)]
    return dict(inputs=sha256(json.dumps(inputs).encode()).hexdigest(), queries=len(queries),
                common=len(common), without_days=len(without.keys), with_days=len(with_days.keys),
                content_weight=weight, content=evaluate(embedding_vectors.VectorSpace([], None, {}), 1.),
                svd_without_days=evaluate(without, 0.), svd_with_days=evaluate(with_days, 0.),
                blend_without_days=evaluate(without, weight), blend_with_days=evaluate(with_days, weight))


def run(database):
    with snapshot(database) as reader:
        groups = reader.rec_evidence.relationship_baskets()
        refs = reader.artists.track_keys(library=True)
        content = artist_model.load_artist_content_vectors(reader)
        published = artist_model.load_artist_vectors(reader)
        weight = rec_params.get_param(reader, 'artist_content_weight')
    playlists = artist_model.artist_baskets_from_tracks(groups.playlists, refs)
    music = artist_model.artist_baskets_from_tracks(groups.albums + groups.artists + groups.content, refs)
    days = artist_model.artist_baskets_from_tracks(groups.listening_days, refs)
    coverage = dict(svd=len(published.keys), content=len(content.keys),
                    both=len(published.index.keys() & content.index.keys()))
    with threadpool_limits(limits=1):
        return dict(published=coverage, playlists=len(playlists), days=len(days),
                    **compare(playlists, music, days, content, weight))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    print(json.dumps(run(parser.parse_args().database), indent=2))
