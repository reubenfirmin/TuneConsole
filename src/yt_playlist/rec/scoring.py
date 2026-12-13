"""Compose the NOW reading used by recommendation ranking and allocation."""
from dataclasses import dataclass

import numpy as np

from yt_playlist.composition import listening_composition as layers
from yt_playlist.rec import embedding_vectors as vectors, rec_params, score_weights, transient, vector_math


# Added to an L2 norm before dividing so a zero/degenerate vector normalises to ~0 rather than raising
# or producing NaNs. Tiny relative to any real unit vector, so it never perturbs a result.
_NORM_EPS = 1e-9


def _audio_tilt_boost(store, now, idx, content_vecs=None, content_snapshot=None, consumed_plays=None):
    """Per-row alignment to the recent-listening audio tilt, including its fading magnitude
    (#45), aligned to V rows via `idx` (key -> row). None when there is no audio tilt or no content
    vectors built. A candidate without a content vector contributes 0, so the term degrades gracefully
    as audio coverage rises rather than being all-or-nothing.

    `content_vecs` (a (keys, CV, cidx) triple) overrides the source: warm callers leave it None and get
    the library content vectors; the cold path passes the discovered-content vectors, whose keys are
    out-of-corpus and so absent from the library store."""
    exclude = {'consumed_plays': consumed_plays} if consumed_plays else {}
    if content_vecs is None or content_snapshot is not None:
        if content_snapshot is None:
            library = store.memoized_read(('audio-tilt-vectors',),
                lambda: vectors.load_content_vectors(store, snapshot=store.rec_model.content_generation()))
        else:
            library = vectors.load_content_vectors(store, snapshot=content_snapshot)
        atilt = transient.audio_centroid_tilt(store, now, content_vecs=library, **exclude)
        content_vecs = library if content_vecs is None else content_vecs
    else:
        atilt = transient.audio_centroid_tilt(store, now, **exclude)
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

    `evidence_vecs` optionally supplies (V, idx) for producing collaborative/session tilts,
    independently of the candidates being scored. Both must use the same embedding space.
    """
    evidence_V, evidence_idx = (V, idx) if evidence_vecs is None else evidence_vecs
    current, st = layers.track_tilts(store, now, evidence_V, evidence_idx)
    consumed = set()
    if (current is not None or st is not None) and hasattr(store, 'history'):
        observations = layers.layer_plays(store, now)
        if current is not None:
            consumed.update(observations.current.items())
        if st is not None:
            consumed.update((observations.earlier_today() if current is not None else observations.today).items())
        consumed = {(key, at) for key, at in consumed if key in evidence_idx}
    exclude = {'consumed_plays': consumed} if consumed else {}
    tilt = transient.centroid_tilt(store, now, evidence_V, evidence_idx, **exclude)
    session_alpha = rec_params.get_param(store, "session_alpha") if st is not None else 0.
    # TODO: normalize this legacy 0–2 strength alongside play/like weights in transient.py.
    # 0 disables this boost; 1 is not neutral (default 0.30). The UI maps it to 0–100%
    # influence strength, not a share of picks; any range cleanup must migrate saved values.
    w = rec_params.get_param(store, "audio_transient_w") if include_audio else 0.
    boost = _audio_tilt_boost(store, now, idx, content_vecs=content_vecs,
                             content_snapshot=content_snapshot, **exclude) if w > 0 else None
    return mood_components_from_inputs(scores, V, tilt, st,
        recent_weight=rec_params.get_param(store, 'mood_alpha') if tilt is not None else 0.,
        session_alpha=session_alpha, audio_boost=boost, audio_weight=w, now_tilt=current,
        now_gain=rec_params.get_param(store, 'now_gain') if current is not None else 0.)


def mood_components_from_inputs(scores, V, tilt, session_tilt, *,
                                recent_weight, session_alpha, audio_boost, audio_weight, now_tilt=None, now_gain=0.):
    base = np.asarray(scores, dtype=np.float64)
    components = {'durable': base.copy(), 'transient': np.zeros(len(base)),
                  'session': np.zeros(len(base)), 'now': np.zeros(len(base)),
                  'audio': np.zeros(len(base))}
    if tilt is not None or session_tilt is not None or now_tilt is not None:
        normalized = V / (np.linalg.norm(V, axis=1, keepdims=True) + _NORM_EPS)
        if tilt is not None:
            components['transient'] = recent_weight * (normalized @ tilt)
        if session_tilt is not None:
            components['session'] = session_alpha * (normalized @ session_tilt)
        if now_tilt is not None:
            components['now'] = now_gain * (normalized @ now_tilt)
    if audio_boost is not None:
        components['audio'] = audio_weight * audio_boost
    components["combined"] = sum(components.values())
    return components


def _apply_mood(scores, store, now, V, idx, content_vecs=None, evidence_vecs=None,
                content_snapshot=None):
    """Blend listening and transient tilts into per-track scores.
    #85: each transient tilt decays internally, per event, on
    its own wall clock (see transient.decay_weight); there is no separate external staleness relax here
    any more, so this just adds the (already-decayed) tilts straight in.

    #88: three tilts from the same recent stream (plays/likes/mood), each at its own timescale, blended
    alongside one another: the transient collaborative centroid tilt (co-listen space, days half-lives),
    the SESSION tilt (layers.session_tilt, same collaborative space, hours half-life: the current
    listening session's carry-over), and the audio centroid tilt (#45, the content space), so ranking
    can lean toward the SOUND (tempo/energy/mood) of what you have been playing, not only its
    genre/era/artist facets. They apply independently: a candidate missing one space simply skips that
    term, and the audio tilt can still fire for recent plays that have a content vector but no
    collaborative one.

    `content_vecs` selects the audio tilt's content-vector source: warm callers leave it None (library
    vectors); the cold path passes the discovered-content vectors so out-of-corpus tracks get the tilt.
    `evidence_vecs` supplies the collaborative evidence corpus when it differs from the candidates.
    """
    return _mood_components(scores, store, now, V, idx, content_vecs, evidence_vecs,
                            content_snapshot)["combined"]


def personalized_track_components(store, taste, matrix, index, now, *, content_only=False,
                                  content_listening=False, evidence_vecs=None, content_vecs=None,
                                  content_snapshot=None, mix_listening=None):
    """Score recordings with the available taste and listening inputs."""
    base = taste.allocated_scores(matrix) if taste else np.zeros(len(matrix))
    if mix_listening is not None:
        space = 'content' if content_only else 'collaborative'
        tilt = mix_listening.direction(space, now, matrix.shape[1])
        weight = 0. if content_only else rec_params.get_param(store, 'audio_transient_w')
        boost = None
        if weight and 'content' in mix_listening.spaces:
            if content_vecs is None:
                content_vecs = vectors.load_content_vectors(store, snapshot=content_snapshot)
            content_matrix = content_vecs[1]
            if content_matrix is not None:
                direction = mix_listening.direction('content', now, content_matrix.shape[1])
                if direction is not None:
                    boost = audio_alignment(index, content_vecs, direction)
        return mood_components_from_inputs(base, matrix, None, None, recent_weight=0., session_alpha=0.,
            audio_boost=boost, audio_weight=weight, now_tilt=tilt, now_gain=1.)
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
                content_snapshot=None, mix_listening=None) -> ScoredSpace:
    """Compute exact full-population scores without constructing full-population trace dicts."""
    components = personalized_track_components(
        store, taste, V, idx, now,
        content_only=content_only, content_listening=content_listening,
        content_snapshot=content_snapshot, mix_listening=mix_listening,
    )
    combined = {keys[i]: float(components["combined"][i]) for i in range(len(keys))}
    recent = {} if mix_listening is not None else None
    inputs = score_weights._axis_inputs(store, keys, now=now, recent=recent)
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
