"""Track neighbor retrieval and collaborative Cluster connection geometry."""
import itertools

import numpy as np

from yt_playlist.core.activity import check_stopping
from yt_playlist.rec import embedding_vectors as vectors, vector_math
from yt_playlist.rec.embedding_vectors import VectorSpace


_rank = vector_math.top_k_scores


def neighbors(store, key, topn=12, exclude=None, *, _space=None):
    """Tracks most similar to one seed track in the served collaborative space."""
    keys, V, idx = vectors.load_vectors(store) if _space is None else _space
    if V is None or key not in idx:
        return []
    return _rank(keys, V, V[idx[key]], (exclude or set()) | {key}, topn)


def track_neighbors(store, key, topn=12):
    """Retrieve the blended neighbors, then try the canonical artist proxy."""
    if topn <= 0:
        return []
    space = vectors.load_vectors(store)
    return (neighbors_blended(store, key, topn=topn, _space=space)
            or neighbors_for_unmodeled(store, key, topn=topn, _space=space))


def neighbors_blended(store, key, topn=12, *, _space=None):
    """Interleave collaborative/content neighbors by rank, including discovery."""
    collab = neighbors(store, key, topn=topn, _space=_space)
    ckeys, CV, cidx = vectors.content_space(store, include_new=True)
    content = (_rank(ckeys, CV, CV[cidx[key]], {key}, topn)
               if CV is not None and key in cidx else [])
    out, seen = [], {key}
    for pair in itertools.zip_longest(collab, content):
        for cand in pair:
            if cand is None or cand[0] in seen:
                continue
            seen.add(cand[0])
            out.append(cand)
            if len(out) >= topn:
                return out
    return out


def neighbors_for_unmodeled(store, key, topn=12, *, _space=None):
    """Proxy an unmodeled seed through recordings sharing any canonical artist credit.

    Each modeled recording contributes once, even when several seed credits match.
    Without stored seed credits or matching modeled work there is no artist proxy.
    """
    keys, V, idx = vectors.load_vectors(store) if _space is None else _space
    if V is None or key not in idx:
        if V is None:
            return []
    else:
        return []
    artists = store.artists.track_keys(keys=[key]).get(key, set())
    if not artists:
        return []
    if hasattr(store.artists, 'track_keys_for_artists'):
        credits = store.artists.track_keys_for_artists(artists)
        rows = [idx[k] for k in credits if k in idx]
    else:
        credits = store.artists.track_keys(keys=list(idx))
        rows = [idx[k] for k in idx if artists.intersection(credits.get(k, ()))]
    if not rows:
        return []
    proxy = vector_math.centroid(V, rows)
    return _rank(keys, V, proxy, {key}, topn) if proxy is not None else []


def _centroid(V, idx, seed_groups):
    target = np.zeros(V.shape[1], dtype=np.float64)
    for ks, w in seed_groups:
        c = vector_math.centroid(V, [idx[k] for k in ks if k in idx])
        if c is not None:
            target += w * c
    n = np.linalg.norm(target)
    return target / n if n > 0 else None


def connection_geometry(store, key, path_keys, exclude=()):
    """Child/path cosine and the modeled track bridging both ends of a cluster edge."""
    space = store.memoized_read(('collaborative-vectors',), lambda: vectors.load_vectors(store))
    return geometry(space, key, path_keys, exclude)


def geometry(space: VectorSpace, key, path_keys, exclude=()):
    """Child/path cosine and bridge from one captured vector generation."""
    keys, V, idx = space
    if V is None or key not in idx:
        return {"score": None, "bridge": None}
    pi = [idx[k] for k in path_keys if k in idx and k != key]
    if not pi:
        return {"score": None, "bridge": None}
    p = V[pi].mean(0)
    p = vector_math.normalize(p)
    c = V[idx[key]]
    score = float(c @ p)
    both = np.minimum(V @ c, V @ p)
    check_stopping()
    excl = set(path_keys) | {key} | set(exclude)
    masked = both.copy()
    excluded_idx = [idx[k] for k in excl if k in idx]
    if excluded_idx:
        masked[excluded_idx] = -np.inf
    bridge = None
    if len(masked):
        best = int(np.argmax(masked))
        if masked[best] > 0:
            bridge = keys[best]
    return {"score": score, "bridge": bridge}
