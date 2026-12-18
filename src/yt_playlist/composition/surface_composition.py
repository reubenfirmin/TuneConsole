"""Storage and model bindings for local recommendation queries."""
from yt_playlist.controllers.surface_queries import SurfaceQueries
from yt_playlist.library import personal_scores
from yt_playlist.rec import rec_params
from yt_playlist.rec.score_traces import LazyTraces


def queries(store):
    return SurfaceQueries(store.rec_query, store.rec_candidates, store.rec_model, store.genres,
        parameter=lambda name: rec_params.get_param(store, name),
        capture=store.memoized_read,
        ranking=lambda now: personal_scores.listener_ranking(store, now),
        traces_for=lambda scored, keys: scored.traces(store, keys),
        lazy_traces=lambda scored, initial: LazyTraces(store, scored, initial))
