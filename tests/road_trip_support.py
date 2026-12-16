"""Road Trip fixture construction and explicitly imported network isolation."""
import pytest

from yt_playlist.rec import road_trip_candidates as candidates
from yt_playlist.rec.road_trip_rules import *
from yt_playlist.rec.road_trip_rules import (
    _axis_genre, _bucket, _mix_source, _neighborhoods, _pool_targets,
    _quota_weights, _refresh_genre_families, _repair_artist_clusters,
)
from yt_playlist.core.activity import Activity


def add_other_input(state, store, client, item):
    from yt_playlist.composition.road_trip_composition import acquisition
    return acquisition(store).add(state, client, item)


def fill_own_facts(state, store, now=0., count=OWN_FACT_LOOKUPS):
    from yt_playlist.composition.road_trip_composition import acquisition
    return acquisition(store).fill(state, now, count)


def _commands(store):
    from yt_playlist.composition.road_trip_composition import transitions
    return transitions(store)


def repick(state, store, now=0., *, own_pool=None):
    return _commands(store).repick(state, now, own_pool=own_pool)


def reroll_slot(state, store, index, now=0.):
    return _commands(store).reroll(state, index, now)


def start_draft(store, recipe, now, seed, previous=None):
    return _commands(store).start(recipe, now, seed, previous)


def apply_recipe(state, store, now, recipe):
    return _commands(store).apply_recipe(state, recipe, now)


def finish_draft(state, store, now=0.):
    return _commands(store).finish(state, now)


def normalized(state, store=None, now=0.):
    return normalized_values(state) if store is None else _commands(store).normalize(state, now)


def set_share(state, party, axis, share, store, now=0.):
    return _commands(store).tilt(state, party, axis, share, now)


def clear_share(state, party, axis, store, now=0.):
    return _commands(store).unpin(state, party, axis, now)


def _install_route_worker_dispatch(monkeypatch):
    """Ensure Activity.start_worker checks the test dispatch hook without double-wrapping."""
    if not getattr(Activity.start_worker, '_road_trip_test_wrapper', False):
        original = Activity.start_worker
        monkeypatch.setattr(Activity, '_road_trip_test_dispatch', None, raising=False)

        def start(work, target, *args, **kwargs):
            dispatch = work._road_trip_test_dispatch
            if dispatch is not None:
                if kwargs.get('worker') == 'road_trip':
                    run = work.worker(
                        'road_trip', target, *(kwargs.get('args') or ()),
                        outcome=kwargs.get('outcome'), **(kwargs.get('kwargs') or {}),
                    )
                    return dispatch(run)
                release = getattr(target, 'release', None)
                if release is not None and work._active.get(release.token) == 'road_trip':
                    return dispatch(target)
            return original(work, target, *args, **kwargs)

        start._road_trip_test_wrapper = True
        monkeypatch.setattr(Activity, 'start_worker', start)


@pytest.fixture(autouse=True)
def route_worker_dispatch(monkeypatch):
    """Control Road Trip acquisition timing without restoring its old executor."""
    _install_route_worker_dispatch(monkeypatch)


def dispatch_route_workers(monkeypatch, dispatch):
    _install_route_worker_dispatch(monkeypatch)
    monkeypatch.setattr(Activity, '_road_trip_test_dispatch', staticmethod(dispatch), raising=False)


def complete_draft(store, client, recipe, now, seed, previous=None):
    """Drive the incremental domain operations for completed-mix assertions."""
    state = start_draft(store, recipe, now, seed, previous)
    while state['pending']:
        add_other_input(state, store, client, state['pending'].pop(0))
    fill_own_facts(state, store, now)
    return finish_draft(state, store, now)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Every outbound lookup their side makes, stubbed: Deezer facts, the Last.fm artist genre, and
    the genre -> top-artists resolution. autouse, because a genre input now reaches three providers
    and a test that forgets one silently makes real network calls (it did).

    Popularity descends with the title length, so 'ArtistA Song 0' is the biggest hit."""
    monkeypatch.setattr(candidates, "_facts",
                        lambda title, artist: {"popularity": 1000 - len(title), "year": 1995,
                                               "genre": "synthpop", "duration": 300})
    monkeypatch.setattr(candidates, "artist_genre", lambda store, artist: None)
    monkeypatch.setattr(candidates, "genre_artists",
                        lambda store, genre, decade=None, limit=12: [])
    return None


def _library(monkeypatch, store, songs):
    """Stand in for the whole collection. `songs` are (key, video_id, title, artist, plays, liked)."""
    monkeypatch.setattr(type(store.rec_query), "library_songs", lambda self: [
        {"key": k, "video_id": v, "title": ti, "artist": ar, "album": "Alb", "thumbnail": None,
         "duration": 300, "genre": "", "year": None, "liked": liked}
        for k, v, ti, ar, plays, liked in songs])
    monkeypatch.setattr(type(store.rec_query), "play_counts", lambda self: {
        k: plays for k, v, ti, ar, plays, liked in songs})


def _recipe(**kw):
    base = {"id": 1, "name": "Beach Run", "own_pct": 50, "familiarity_pct": 50,
            "target_minutes": 60, "artists": ["ArtistA"], "genres": []}
    return {**base, **kw}


def _stub_pools(monkeypatch, store=None, own_count=40, other_count=40, own_plays=None,
                own_genre=lambda i: "Rock", own_year=lambda i: 1990 + (i % 3) * 10):
    """A library of 5-minute songs on your side and an equally deep pool on theirs, so ratio
    assertions are exact. Your side is stubbed at the library query - the real seam now - and theirs
    at the per-input fetch."""
    songs = [{"key": f"k{i}", "video_id": f"m{i}", "title": f"Mine {i}",
              "artist": f"Mine Artist {i}", "album": "", "thumbnail": None, "duration": 300,
              "genre": own_genre(i), "year": own_year(i), "liked": False}
             for i in range(own_count)]
    if store is not None:
        monkeypatch.setattr(type(store.rec_query), "library_songs", lambda self: songs)
        monkeypatch.setattr(type(store.rec_query), "play_counts",
                            lambda self: {f"k{i}": (own_plays or (lambda i: i))(i) for i in range(own_count)})

    def songs_fn(client, kind, name, cap, store=None, decade=None):
        rows = [{"video_id": f"t{i}", "title": f"Theirs {i}", "artist": f"Their Artist {i}",
                 "album": "", "thumbnail": None, "duration": 300, "genre": "synthpop"}
                for i in range(other_count)]
        return rows[:cap], []

    monkeypatch.setattr(candidates, "other_input_songs", songs_fn)
    monkeypatch.setattr(candidates, "_facts",
                        lambda title, artist: {"popularity": 900 - int(title.split()[-1]),
                                               "year": 1980, "genre": "synthpop", "duration": 300})
