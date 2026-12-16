"""Explain all or selected recordings from one ranked population."""
from collections.abc import Mapping

import numpy as np

from yt_playlist.rec import score_weights
from yt_playlist.rec.scoring import ScoredSpace, score_space


def _audio_coverage_subset(store, keys):
    if hasattr(store.rec_query, 'audio_feature_keys'):
        return store.rec_query.audio_feature_keys(keys)
    return store.memoized_read(('track-audio-coverage',), lambda: set(store.rec_query.track_audio_features()))


def traces_for_keys(store, scored: ScoredSpace, subset_keys) -> dict[str, dict]:
    """Construct exact per-key decision traces ONLY for `subset_keys`."""
    wanted = [key for key in dict.fromkeys(subset_keys) if key in scored.index]
    if not wanted:
        return {}
    axis_details = score_weights.axis_details_for_subset(store, wanted, scored.axis_state, scored.axis_centers)
    audio_keys = _audio_coverage_subset(store, wanted)
    cap = scored.axis_cap
    components = scored.components
    traces = {}
    for key in wanted:
        i = scored.index[key]
        axis = axis_details.get(key, {"axes": {}, "raw_product": 1.0, "breadth": 1.0})
        traces[key] = {
            "durable": float(components["durable"][i]),
            "contexts": [],
            "transient_delta": float(components["transient"][i]),
            "session_delta": float(components["session"][i]),
            "now_delta": float(components["now"][i]),
            "audio_delta": float(components["audio"][i]),
            "combined": float(components["combined"][i]),
            "rank_base": float(scored.rank_base[key]),
            "axes": axis["axes"], "axis_labels": {
                "genre": axis.get("genre"), "era": axis.get("era"),
                "artist": axis.get("artist"), "popularity": axis.get("popularity_band")},
            "metadata_present": {**axis.get("metadata_present", {}),
                                 "audio": key in audio_keys},
            "breadth": float(axis.get("breadth", 1.0)),
            "axis_product": float(axis.get("raw_product", 1.0)),
            "axis_applied": float(min(cap, axis.get("raw_product", 1.0))),
            "axis_cap": float(cap), "final": float(scored.scores[key]),
        }
    return traces


def attach_context_contributions(store, taste, items, *, vectors=None, index=None):
    """Populate `trace['contexts']` ONLY for displayed items, loading vectors by key when needed."""
    if not taste or not items:
        return
    need = [item for item in items if item.trace is not None]
    if not need:
        return
    if vectors is not None and index is not None:
        for item in need:
            row = index.get(item.key)
            if row is None:
                continue
            contributions = taste.context_contributions(vectors[row])
            order = np.argsort(-contributions)[:3]
            item.trace['contexts'] = [{'name': taste.titles[i], 'contribution': float(contributions[i])}
                                      for i in order if contributions[i] > 0]
        return
    rows = store.rec_model.vectors_by_keys([item.key for item in need])
    for item in need:
        raw = rows.get(item.key)
        if raw is None:
            continue
        vec = np.frombuffer(raw, dtype=np.float32)
        contributions = taste.context_contributions(vec)
        order = np.argsort(-contributions)[:3]
        item.trace['contexts'] = [{'name': taste.titles[i], 'contribution': float(contributions[i])}
                                  for i in order if contributions[i] > 0]


class LazyTraces(Mapping):
    """On-demand trace mapping backed by a ScoredSpace so explain callers trace only accessed keys."""

    def __init__(self, store, scored: ScoredSpace, initial=None):
        self._store = store
        self._scored = scored
        self._cache = dict(initial or {})

    def __getitem__(self, key):
        if key not in self._scored.index:
            raise KeyError(key)
        trace = self._cache.get(key)
        if trace is None:
            built = traces_for_keys(self._store, self._scored, (key,))
            trace = built[key]
            self._cache[key] = trace
        return trace

    def __contains__(self, key):
        return key in self._scored.index

    def __iter__(self):
        return iter(self._scored.index)

    def __len__(self):
        return len(self._scored.index)


def score_with_traces(store, taste, keys, V, idx, now):
    """Use the same scored population for the full Taste sample and on-demand explanations."""
    scored = score_space(store, taste, keys, V, idx, now)
    return scored.scores, traces_for_keys(store, scored, scored.keys)
