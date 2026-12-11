"""Shared numeric rules for independent track/artist model and retrieval owners."""
import numpy as np

NORM_EPS = 1e-9


def clamp(value, lo, hi):
    """Bound a scalar into the closed interval [lo, hi]."""
    return lo if value < lo else hi if value > hi else value


def normalize(v):
    """L2-normalize one vector; degenerate zero vectors remain finite."""
    return v / (np.linalg.norm(v) + NORM_EPS)


def unit(v):
    """L2-normalize a vector using its exact norm, returning v unchanged when zero."""
    norm = float(np.sqrt(np.einsum("i,i->", v, v, optimize=False)))
    return v / norm if norm > 0 else v


def cosine(a, b):
    """Dot product of two unit-normalized vectors."""
    return float(np.einsum("i,i->", a, b, optimize=False))


def centroid(matrix, rows):
    """Unit centroid of `matrix[rows]`, or None when `rows` is empty or degenerate."""
    if not rows:
        return None
    center = matrix[rows].mean(0)
    norm = np.linalg.norm(center)
    return center / norm if norm > 0 else None


def top_k_scores(keys, matrix, target, exclude=(), topn=12):
    """Return the top-`topn` (key, score) pairs by dot product, skipping `exclude`."""
    if topn <= 0 or len(keys) == 0:
        return []
    sims = matrix @ target
    limit = topn + len(exclude)
    if limit < len(sims):
        candidates = np.argpartition(-sims, limit - 1)[:limit]
        order = candidates[np.argsort(-sims[candidates], kind='stable')]
    else:
        order = np.argsort(-sims, kind='stable')
    out = []
    for j in order:
        key = keys[j]
        if key in exclude:
            continue
        out.append((key, float(sims[j])))
        if len(out) >= topn:
            break
    return out


def rank_by_context(keys, vectors, context, eligible, k=20):
    """Select candidates nearest the context centroid, with stable identity ties."""
    idx = {key: i for i, key in enumerate(keys)}
    context = sorted(context & set(idx))
    if not context or not eligible:
        return set()
    centroid = vectors[[idx[key] for key in context]].mean(0)
    norm = np.linalg.norm(centroid)
    if norm < NORM_EPS:
        return set()
    scores = vectors @ (centroid / norm)
    return set(sorted(eligible, key=lambda key: (-float(scores[idx[key]]), key))[:k])


def percentile_scores(scores) -> dict:
    """Ascending average ranks in (0, 1]; tied raw scores share their mean rank.

    Ranks bound the influence of extreme values before multiplicative taste
    weights. They intentionally still depend on the candidate pool's size.
    """
    if not scores:
        return {}
    n = len(scores)
    by_val = {}
    for k, s in scores.items():
        by_val.setdefault(s, []).append(k)
    out, taken = {}, 0
    for s in sorted(by_val):
        ks = by_val[s]
        avg_rank = (2 * taken + len(ks) + 1) / 2.0
        for k in ks:
            out[k] = avg_rank / n
        taken += len(ks)
    return out


def blend_spaces(collab_s, content_s, w):
    """Blend comparable percentile ranks; keys in only one space retain its score."""
    cn, tn = percentile_scores(collab_s), percentile_scores(content_s)
    blended = {}
    for k in cn.keys() | tn.keys():
        has_c, has_t = k in cn, k in tn
        if has_c and has_t:
            blended[k] = (1.0 - w) * cn[k] + w * tn[k]
        elif has_c:
            blended[k] = cn[k]
        else:
            blended[k] = tn[k]
    return blended
