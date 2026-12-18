"""Bind the listening-layer controller to one coherent recommendation reader."""
from yt_playlist.controllers.listening_layers import ListeningLayers
from yt_playlist.library.listening_evidence import staged_plays
from yt_playlist.library.listening_window import listening_window
from yt_playlist.rec import embedding_vectors, layers, rec_params


def layer_plays(store, now):
    def capture():
        stages = staged_plays(store, now)
        return layers.LayerPlays.from_stages(stages)
    return store.memoized_read(('listener-layer-plays', now), capture)


def observed_layer_plays(store, now):
    return store.memoized_read(('observed-layer-plays', now),
        lambda: _window_plays(store, now, lambda start: store.history.play_events_since(start, include_live=True)))


def _window_plays(store, now, events):
    window = listening_window(store, now)
    start = min(start for start, _ in window.days.values())
    if window.active is not None:
        start = min(start, window.active.started_at)
    return window.read(events(start), observed=True)


def today_coverage(store, now):
    observed = observed_layer_plays(store, now)
    accepted = layer_plays(store, now)
    return {'tracks': len(observed.today.keys() | observed.current.keys()),
            'eligible_tracks': len(accepted.today.keys() | accepted.current.keys()),
            'latest_day': store.history.latest_dated_listening()}


def recent_evidence(store, now):
    captured = layer_plays(store, now)
    latest = {**captured.today, **captured.current}
    snapshot = store.rec_model.content_generation(keys=list(latest))
    _keys, vectors, index = embedding_vectors.load_content_vectors(store, snapshot=snapshot)
    return layers.RecentEvidence(latest, [], vectors, index if vectors is not None else {}, captured)


def listening(store):
    return ListeningLayers(parameter=lambda name: rec_params.get_param(store, name),
        evidence=lambda now: recent_evidence(store, now))


def now_mode_mix(store, now, **kw):
    return listening(store).now_mode_mix(now, **kw)


def now_mode_posterior(store, now):
    return listening(store).now_mode_posterior(now)


def session_mode_mix(store, now, **kw):
    return listening(store).session_mode_mix(now, **kw)


def evidence_coverage(store, now, **kw):
    return listening(store).evidence_coverage(now, **kw)
