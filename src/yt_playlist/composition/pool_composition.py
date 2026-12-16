"""Bind pool acquisition and guarded publication to the library."""
from contextlib import contextmanager
from types import SimpleNamespace

from yt_playlist.controllers.pool_preparation import FreshAcquisition, LibraryPoolPreparation
from yt_playlist.library import mix_listening, personal_scores
from yt_playlist.rec import embedding_vectors, home_themes, home_vibe, library_pool_inputs as library_pool, measurement, recording_ranking, road_trip_candidates


def scheduled(store, now, *, checkpoint=None):
    """Run one ranking turn for explicit requests and after model preparation."""
    measurement.maintain_storage(store, now)
    mix_listening.prepare(store, now)
    personal_scores.prepare(store, now)
    if checkpoint:
        checkpoint()
    return recording_ranking.run_batch(store, now)


def builds(ctx):
    from yt_playlist.controllers.pool_preparation import PoolBuilds
    from yt_playlist.controllers.youtube.accounts import catalog_client
    return PoolBuilds(client=lambda: catalog_client(ctx.client_provider()),
        populate=lambda client, now, include_genres=(), avoid_genres=(), on_progress=lambda text: None:
            fresh(ctx.store).populate(client, now, include_genres, avoid_genres, on_progress),
        prepare_fresh=lambda now: scheduled(ctx.store, now),
        prepare_library=lambda now, parameters: library(ctx.store).prepare(now, parameters),
        now=ctx.now_fn, logger=ctx.logger)


def fresh(store):
    return FreshAcquisition(store.rec_query, store.discovery, store.rec_model, store.genres, store.tracks,
        options=lambda: home_themes.genre_options(store),
        artists=lambda genre, **kwargs: road_trip_candidates.genre_artists(store, genre, **kwargs),
        songs=lambda client, artist, limit: road_trip_candidates.other_input_songs(client, 'artist', artist, limit, store),
        rebuild=lambda: embedding_vectors.build_discovered_content_vectors(store))


def populate_fresh(store, client, now, include_genres=(), avoid_genres=(), on_progress=lambda message: None):
    return fresh(store).populate(client, now, include_genres, avoid_genres, on_progress)


def prepare_fresh(store, now):
    return scheduled(store, now)


def prepare_library(store, now, parameters):
    return library(store).prepare(now, parameters)


def library(store):
    @contextmanager
    def snapshot():
        with store.read_snapshot() as captured:
            reader = captured.store
            yield SimpleNamespace(calculate=lambda now, parameters: library_pool._calculate(reader, now, parameters),
                release=captured.release_reader, publish=captured.publish_ordered)

    return LibraryPoolPreparation(store.recommendations,
        vibe=lambda now: home_vibe.current(store, now), scheduled=lambda now: scheduled(store, now),
        snapshot=snapshot)
