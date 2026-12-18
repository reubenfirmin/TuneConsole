"""Preference refreshes reuse the established models and update saved ranking provenance."""
from pathlib import Path
from contextlib import ExitStack, closing
from types import SimpleNamespace
from unittest.mock import Mock, call

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient
import numpy as np
import pytest

from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import (
    bounded_consumer_schema, initialize_consumer, mock_snapshot_coordinator,
    native_sql_calls, reuse_reporting_reader,
    without_query_timing,
)
from yt_playlist.composition.store import Store
from yt_playlist.composition import pool_composition
from yt_playlist.library import personal_scores
from yt_playlist.rec import embedding_training as embed, listener_affinity, rec_params, recording_ranking
from yt_playlist.core import personal_score_cache
from yt_playlist.util import genre_map


def no_fit(*args, **kwargs):
    pytest.fail('Preference changes must not fit a new model')


@pytest.fixture(scope='module')
def preference_schema():
    with bounded_consumer_schema((('house', 'House'), ('techno', 'Techno'),
                                 ('jazz', 'Jazz'), ('rock', 'Rock')),
                                 snapshot_guards=False) as schema:
        yield schema


@pytest.fixture
def preference_store(preference_schema, tmp_path, monkeypatch):
    """Real preference SQL/ranking/publication below snapshot coordination.

    The complete control sequences run synchronously with no competing writer.
    Captured-input races retain actual guards in the worker workflows below.
    """
    database = Store(tmp_path / 'preference-controls.db')
    with closing(database.conn):
        database.conn.execute('PRAGMA synchronous=OFF')
        initialize_consumer(database, preference_schema, snapshot_guards=False)
        database.conn.execute('PRAGMA wal_autocheckpoint=0')
        with mock_snapshot_coordinator(database, monkeypatch):
            yield database

def candidate(store, key):
    return next((row for row in pool(store, 'wheelhouse') if row['key'] == key), None)


def pool(store, lane):
    return store.recommendations.page('home', 'all', lane)

@pytest.fixture
def taste_parameter_inputs(monkeypatch):
    # These workflows change one scalar control and actual facet weights.
    # Supply the other registered defaults as completed lower inputs; parameter
    # persistence/clamping has its own owners. Keep real SQL reads for the
    # edited control in policy capture, due decisions and served ranking.
    defaults = {spec.name: spec.default for spec in rec_params.PARAMS}
    get_param = rec_params.get_param
    monkeypatch.setattr(rec_params, 'get_param', lambda reader, name:
        get_param(reader, name) if name == 'comfort_min_plays' else defaults[name])


@pytest.fixture
def genre_ranking(preference_store, monkeypatch, taste_parameter_inputs):
    """Native genre weighting/publication with completed lower model inputs."""
    store = preference_store
    seed_publication_subjects(store, [
        {'key': f'genre {index}|artist', 'title': f'Genre {index}', 'artist': 'Artist',
         'video_id': f'genre-{index}', 'genre': genre}
        for index, genre in enumerate(('Techno', 'Techno', 'Jazz', 'Jazz'))])
    store.rec_model.replace_rec_vectors([
        (f'genre {i}|artist', np.array([1., i / 4], np.float32).tobytes()) for i in range(4)])
    # Supply equal listener scores. Keep the real genre adjustment and ranking.
    store.accounts.upsert_account('listener', None, True)

    def equal_recording_affinity(reader, account, now, *, publication):
        return {'recording': {key: {'score': .5} for key in reader.rec_query.library_keys()},
                'artist': {}, 'release': {}}

    monkeypatch.setattr(listener_affinity, 'for_listener', equal_recording_affinity)
    monkeypatch.setattr(embed, 'build_vectors_from_baskets', no_fit)
    vectors = store.rec_model.get_rec_vectors()
    yield store, 'genre 0|artist', 'genre:' + genre_map.family('Techno')
    assert store.rec_model.get_rec_vectors() == vectors


@pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')
def test_genre_edits_reset_and_restore_update_scores_and_served_provenance(
        genre_ranking):
    store, key, axis = genre_ranking
    assert pool_composition.scheduled(store, 2000) is not None
    original = candidate(store, key)
    assert original is not None and len(pool(store, 'wheelhouse')) == 4
    original_pool = pool(store, 'wheelhouse')
    vectors = store.rec_model.get_rec_vectors()

    def rerank():

        assert pool_composition.scheduled(store, 2000) is not None

    for weight in (.5, 1.5, 0):
        # This original workflow owns persisted edits, real rank changes and
        # publication provenance. The separate taste-control workflow owns
        # HTTP requests and worker scheduling across those same transitions.
        store.rec_model.set_weight(axis, weight, lo=0, now=2000)
        rerank()
        assert store.rec_model.get_weights(now=2000)[axis] == weight
        row = candidate(store, key)
        if weight == 0:
            assert row is None
            assert [item['key'] for item in pool(store, 'wheelhouse')] == ['genre 2|artist', 'genre 3|artist']
        else:
            assert (row['score'] < original['score']) == (weight < 1)


        assert store.rec_model.get_rec_vectors() == vectors

    store.rec_model.reset_weights()
    rerank()
    assert axis not in store.rec_model.weight_records()
    assert pool(store, 'wheelhouse') == original_pool

    store.rec_model.set_weight(axis, .5, now=2000)
    store.rec_model.save_taste_settings([], 2000)
    rerank()
    saved = pool(store, 'wheelhouse')
    saved_score = candidate(store, key)['score']
    assert len(saved) == 4
    store.rec_model.set_weight(axis, 1.5, now=2000)
    rerank()
    assert candidate(store, key)['score'] != saved_score
    assert store.rec_model.restore_taste_settings([])
    rerank()
    assert candidate(store, key)['score'] == saved_score
    assert pool(store, 'wheelhouse') == saved

    assert store.rec_model.get_rec_vectors() == vectors


@pytest.fixture
def small_taste_ranking(preference_store, monkeypatch, taste_parameter_inputs):
    """Real ranking controls/publications, with completed lower candidate inputs."""
    store = preference_store
    iid = store.accounts.upsert_account('Listener', None, True)
    seed_publication_subjects(store, [
        {'key': f'song {i}|artist {i}', 'title': f'Song {i}', 'artist': f'Artist {i}',
         'video_id': f'control-{i}', 'genre': 'Techno'} for i in range(4)])
    keys = [store.tracks.identity_key_for_video(f'control-{i}') for i in range(4)]
    store.history.import_play_events(iid, [
        (key, f'control-{i}', 1000 - day * 86400)
        for i, key in enumerate(keys) for day in range(31, 36)])
    store.rec_model.replace_rec_vectors([
        (key, np.array([1., i / 4], np.float32).tobytes()) for i, key in enumerate(keys)])
    personal_score_cache.put(store, personal_scores.PersonalScores(
        (), 1000, 3000, None, {}, None, recording_scores={keys[0]: 1., keys[1]: .5},
        deep_cuts={keys[2]: .8, keys[3]: .4}))
    monkeypatch.setattr(embed, 'build_vectors_from_baskets', no_fit)
    vectors = store.rec_model.get_rec_vectors()
    yield store
    assert store.rec_model.get_rec_vectors() == vectors


@pytest.fixture
def taste_controls(preference_store, monkeypatch):
    """Exercise the real resource and worker entry point, without starting a model job."""
    from yt_playlist.rec.rec_worker import RecWorker
    from yt_playlist.web.routes import taste

    store = preference_store
    worker = RecWorker.__new__(RecWorker)
    worker._schedule = Mock()
    ctx = SimpleNamespace(store=store, rec_worker=worker, now=lambda: 2000,
        templates=Jinja2Templates(directory=str(Path(taste.__file__).parents[1] / 'templates')))
    app = FastAPI()
    # Keep the actual handlers and HTTP dispatch for this complete control
    # sequence. Unrelated panels, model selection and chart routes need no
    # dependency construction in a test that never requests them.
    from fastapi import APIRouter

    controls = {'/taste/checkpoint', '/taste/checkpoint/restore', '/taste/param',
                '/taste/reset-param', '/taste/weight', '/taste/reset-all'}

    class ControlRoutes(APIRouter):
        def add_api_route(self, path, endpoint, **kwargs):
            if path in controls and kwargs.get('methods') == ['POST']:
                return super().add_api_route(path, endpoint, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(taste, 'APIRouter', ControlRoutes)
        router = taste.build(ctx)
    assert {(route.path, frozenset(route.methods)) for route in router.routes} == {
        (path, frozenset({'POST'})) for path in controls}
    app.include_router(router)
    with TestClient(app) as client:
        yield client, worker._schedule


@pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')
def test_taste_controls_rerank_saved_pools_after_edits_resets_and_checkpoint_restore(
        small_taste_ranking, taste_controls):
    # The next ranking turn picks up the control changes, with no new fit.
    store = small_taste_ranking
    client, schedule = taste_controls
    recording_ranking.run_batch(store, 2000)

    def rerank():

        recording_ranking.run_batch(store, 2000)

    vectors = store.rec_model.get_rec_vectors()
    original = pool(store, 'wheelhouse')
    assert len(original) == 4
    assert [r['key'] for r in original] == [f'song {i}|artist {i}' for i in (0, 2, 1, 3)]
    original_comfort = pool(store, 'comfort')
    assert len(original_comfort) == 4
    assert client.post('/taste/checkpoint').status_code == 200
    assert client.post('/taste/param', data={'name': 'comfort_min_plays', 'value': 12}).status_code == 200
    assert rec_params.get_param(store, 'comfort_min_plays') == 12
    rerank()
    assert pool(store, 'comfort') == []
    assert client.post('/taste/reset-param', data={'name': 'comfort_min_plays'}).status_code == 200
    assert rec_params.get_param(store, 'comfort_min_plays') == 4
    rerank()
    assert pool(store, 'comfort') == original_comfort
    assert client.post('/taste/weight', data={'axis': 'lane:deep_cut', 'weight': 3}).status_code == 200
    assert store.rec_model.get_weights(now=2000)['lane:deep_cut'] == 3
    rerank()
    changed = pool(store, 'wheelhouse')
    assert [r['key'] for r in changed] == [f'song {i}|artist {i}' for i in (2, 3, 0, 1)]

    assert client.post('/taste/reset-all').status_code == 200
    assert 'lane:deep_cut' not in store.rec_model.weight_records()
    rerank()
    assert pool(store, 'wheelhouse') == original
    assert client.post('/taste/param', data={'name': 'comfort_min_plays', 'value': 12}).status_code == 200
    assert client.post('/taste/weight', data={'axis': 'lane:deep_cut', 'weight': 3}).status_code == 200
    assert client.post('/taste/checkpoint/restore').status_code == 200
    assert rec_params.get_param(store, 'comfort_min_plays') == 4
    assert store.rec_model.weight_records() == {}

    assert pool(store, 'wheelhouse') == original
    assert pool(store, 'comfort') == original_comfort
    assert client.post('/taste/param', data={'name': 'comfort_min_plays', 'value': 12}).status_code == 200
    rerank()
    assert client.post('/taste/reset-all').status_code == 200
    assert rec_params.get_param(store, 'comfort_min_plays') == 4
    assert store.rec_model.weight_records() == {}
    rerank()
    assert pool(store, 'wheelhouse') == original
    assert pool(store, 'comfort') == original_comfort
    assert not schedule.called
    assert store.rec_model.get_rec_vectors() == vectors
