"""Compose the NOW reading used by recommendation ranking and allocation."""
from dataclasses import dataclass

import numpy as np

from yt_playlist.rec import embedding_vectors as vectors, rec_params, score_weights, transient, vector_math


# Added to an L2 norm before dividing so a zero/degenerate vector normalises to ~0 rather than raising
# or producing NaNs. Tiny relative to any real unit vector, so it never perturbs a result.
_NORM_EPS = 1e-9


def _audio_tilt_boost(store, now, idx, content_vecs=None, content_snapshot=None):
    """Per-row alignment to the recent-listening audio tilt, including its fading magnitude
    (#45), aligned to V rows via `idx` (key -> row). None when there is no audio tilt or no content
    vectors built. A candidate without a content vector contributes 0, so the term degrades gracefully
    as audio coverage rises rather than being all-or-nothing.

    `content_vecs` (a (keys, CV, cidx) triple) overrides the source: warm callers leave it None and get
    the library content vectors; the cold path passes the discovered-content vectors, whose keys are
    out-of-corpus and so absent from the library store."""
    if content_vecs is None or content_snapshot is not None:
        if content_snapshot is None:
            library = store.memoized_read(('audio-tilt-vectors',),
                lambda: vectors.load_content_vectors(store, snapshot=store.rec_model.content_generation()))
        else:
            library = vectors.load_content_vectors(store, snapshot=content_snapshot)
        atilt = transient.audio_centroid_tilt(store, now, content_vecs=library)
        content_vecs = library if content_vecs is None else content_vecs
    else:
        atilt = transient.audio_centroid_tilt(store, now)
    if atilt is None:
        return None
    return audio_alignment(idx, content_vecs, atilt)


def audio_alignment(idx, content_vecs, tilt):
    _keys, CV, cidx = content_vecs
    if CV is None:
        return None
    boost = np.zeros(len(idx))
    matched_r, matched_ci = [], []
    for k, r in idx.items():
        ci = cidx.get(k)
        if ci is not None:
            matched_r.append(r)
            matched_ci.append(ci)
    if matched_r:
        boost[matched_r] = CV[matched_ci] @ tilt
    return boost


def _mood_components(scores, store, now, V, idx, content_vecs=None, evidence_vecs=None,
                     content_snapshot=None, *, include_audio=True):
    """Return the exact additive vector-score components used by `_apply_mood`.

    `evidence_vecs` optionally supplies (V, idx) for producing the recent adjustment,
    independently of the candidates being scored. Both must use the same embedding space.
    """
    evidence_V, evidence_idx = (V, idx) if evidence_vecs is None else evidence_vecs
    tilt = transient.centroid_tilt(store, now, evidence_V, evidence_idx)
    w = rec_params.get_param(store, "audio_transient_w") if include_audio else 0.
    boost = _audio_tilt_boost(store, now, idx, content_vecs=content_vecs,
                             content_snapshot=content_snapshot) if w > 0 else None
    return mood_components_from_inputs(scores, V, tilt,
        recent_weight=rec_params.get_param(store, 'mood_alpha') if tilt is not None else 0.,
        audio_boost=boost, audio_weight=w)


def mood_components_from_inputs(scores, V, tilt, *, recent_weight, audio_boost, audio_weight):
    base = np.asarray(scores, dtype=np.float64)
    components = {'durable': base.copy(), 'transient': np.zeros(len(base)),
                  'session': np.zeros(len(base)), 'now': np.zeros(len(base)),
                  'audio': np.zeros(len(base))}
    if tilt is not None:
        normalized = V / (np.linalg.norm(V, axis=1, keepdims=True) + _NORM_EPS)
        components['transient'] = recent_weight * (normalized @ tilt)
    if audio_boost is not None:
        components['audio'] = audio_weight * audio_boost
    components["combined"] = sum(components.values())
    return components


def _apply_mood(scores, store, now, V, idx, content_vecs=None, evidence_vecs=None,
                content_snapshot=None):
    return _mood_components(scores, store, now, V, idx, content_vecs, evidence_vecs,
                            content_snapshot)["combined"]


def personalized_track_components(store, taste, matrix, index, now, *, content_only=False,
                                  content_listening=False, evidence_vecs=None, content_vecs=None,
                                  content_snapshot=None):
    """Score recordings with the available taste and listening inputs."""
    base = taste.allocated_scores(matrix) if taste else np.zeros(len(matrix))
    if not content_only or content_listening:
        # The content-space listening tilts already align against these rows.
        # The cross-space audio term is only used for collaborative scores.
        return _mood_components(base, store, now, matrix, index, content_vecs, evidence_vecs,
                                content_snapshot, include_audio=not content_only)
    return {'combined': base}


@dataclass(frozen=True)
class ScoredSpace:
    """Population-wide personal scores and compact state needed for subset explanations."""
    keys: tuple[str, ...]
    index: dict[str, int]
    scores: dict[str, float]
    rank_base: dict[str, float]
    components: dict[str, np.ndarray]
    axis_state: dict | None
    axis_centers: dict[str, float | None] | None
    axis_cap: float
    taste: object
    top_order: tuple[str, ...]


def score_space(store, taste, keys, V, idx, now, *, content_only=False, content_listening=False,
                content_snapshot=None) -> ScoredSpace:
    """Compute exact full-population scores without constructing full-population trace dicts."""
    components = personalized_track_components(
        store, taste, V, idx, now,
        content_only=content_only, content_listening=content_listening,
        content_snapshot=content_snapshot,
    )
    combined = {keys[i]: float(components["combined"][i]) for i in range(len(keys))}
    inputs = score_weights._axis_inputs(store, keys, now=now)
    cap = float(rec_params.get_param(store, "axis_weight_cap"))
    if inputs is None:
        axis_state, axis_centers, rank_base, final = None, None, combined, combined
    else:
        mult, axis_centers = score_weights._compute_axis_weights(inputs, with_centers=True)
        axis_state = score_weights._axis_state(inputs)
        rank_base = vector_math.percentile_scores(combined)
        final = {k: rank_base[k] * min(cap, mult.get(k, 1.0)) for k in combined}
    top_order = tuple(sorted(final, key=lambda key: -final[key]))
    return ScoredSpace(
        keys=tuple(keys), index=dict(idx), scores=final, rank_base=rank_base,
        components=components, axis_state=axis_state, axis_centers=axis_centers,
        axis_cap=cap, taste=taste, top_order=top_order,
    )
