"""Flagged listening experiment: combined signals, durable labels and metadata-only APIs."""
import json
from pathlib import Path
import shutil
from statistics import median
import subprocess
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from yt_playlist.controllers.audio_capture import AudioCapture
from yt_playlist.core import features
from yt_playlist.repos import audio_annotations
from yt_playlist.composition.store import Store
from yt_playlist.rec import audio_vibe_prediction, home_vibe
from experiments.audio_lab_tools.legacy import audio_vibe_prediction as historical_prediction
from yt_playlist.web.app import create_app
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, mock_snapshot_coordinator,
    native_sql_calls, reuse_reporting_reader, without_query_timing,
)
from tests.home_fixture_support import home_page_bytecode, without_metadata_providers


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema):
    return _pristine_empty_schema


@pytest.fixture
def feedback_restart_routes(monkeypatch):
    """Keep annotation HTTP, SQL and restart below unrelated feature setup."""
    from tests.genre_catalog_support import bound_catalog
    from tests.store_fixture_support import use_native_sql_calls
    from yt_playlist.providers import genres
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes

    # This case owns real annotation transactions and populated Store admission.
    # SQL timing and other routes have independent owners.
    bound_catalog(monkeypatch, entries=())
    use_native_sql_calls(monkeypatch)
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [module.build(ctx)
                        for module in (app_update, audio_vibes)])
    monkeypatch.setattr(genres, 'configure', lambda *args, **kwargs: None)


@pytest.fixture
def feedback_restart_store(tmp_path, _pristine_current_schema, feedback_restart_routes):
    with _file_consumer_store(tmp_path, _pristine_current_schema) as store:
        yield store


@pytest.fixture(scope='module')
def audio_flag_schema():
    with bounded_consumer_schema((), snapshot_guards=False) as schema:
        yield schema


@pytest.fixture
def audio_flag_store(tmp_path, audio_flag_schema, monkeypatch, native_sql_calls,
                     without_query_timing, home_page_bytecode, without_metadata_providers):
    from fastapi import APIRouter
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, charts, home, playlists

    # Keep the complete rendered flag and origin workflow in one actual app.
    # Other route registration and snapshot conflict handling have their own owners.
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [module.build(ctx) for module in
                        (app_update, audio_vibes, charts, home, playlists)])
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())
    monkeypatch.setattr(webapp, '_install_idle_shutdown', lambda *args: None)
    templates = webapp.Jinja2Templates

    def compiled_templates(*args, **kwargs):
        result = templates(*args, **kwargs)
        result.env.bytecode_cache = home_page_bytecode
        return result

    monkeypatch.setattr(webapp, 'Jinja2Templates', compiled_templates)
    with _file_consumer_store(tmp_path, audio_flag_schema, snapshot_guards=False) as store:
        with mock_snapshot_coordinator(store, monkeypatch):
            yield store


def attributes():
    return {'version': 'audio-attributes-1', 'sample_rate': 44100, 'channels': 2, 'seconds': 10,
        'runtime': 'essentia-csp-audio-2', 'meyda_version': '5.6.3', 'scope': 'excerpt', 'values': {
            'integrated_lufs': -14.2, 'momentary_lufs_mean': -14.1, 'short_term_lufs_mean': -14.3,
            'excerpt_loudness_range_lu': 1.2, 'tempo_bpm': 124.0, 'tempo_confidence': 2.1,
            'beat_interval_cv': .03, 'beat_count': 20, 'rms': .2, 'peak': .9,
            'rms_dbfs': -13.98, 'peak_dbfs': -.92, 'crest_factor': 4.5,
            'peak_normalized_rms_dbfs': -13.06, 'clipped_fraction': 0.0,
            'zero_crossings_per_second': 1000.0, 'spectral_centroid_hz': 2500.0,
            'spectral_flatness': .1, 'spectral_rolloff_hz': 6000.0, 'spectral_spread_hz': 1000.0,
            'spectral_slope': -.01, 'spectral_skewness': 2.0, 'spectral_kurtosis': 3.0,
            'spectral_crest': 10.0, 'perceptual_spread': .5, 'perceptual_sharpness': 1.0,
            'bark_loudness': 20.0}}


def sample(*, run_id=None, point='thirty', **tags):
    scores = {f'tag{i}': 0.0 for i in range(50 - len(tags))} | tags
    target = {'thirty': 30.0, 'middle': 120.0, 'two_thirds': 160.0}[point]
    return {'id': str(uuid4()), 'run_id': run_id or str(uuid4()), 'point': point,
        'target_seconds': target, 'position_seconds': target + .1, 'source_position_seconds': target,
        'duration_seconds': 240.0, 'video_id': 'observed_song', 'title': 'Observed title',
        'artist': 'Observed artist', 'metadata_verified': False, 'analysis_location': 'youtube_tab',
        'audio_transferred_to_app': False, 'source_identity_verified': False,
        'recommendation_adoption': False, 'raw_audio_retained': False, 'analysed_seconds': 8.992,
        'embedding': {'version': 'musicnn-embedding-1', 'layer': 'model/dense/BiasAdd',
                      'graph_policy': 'restore-fused-preactivation-1', 'pooling': 'mean_full_patches',
                      'patches': 3, 'values': [0.1] * 200},
        'tags': scores, 'model': 'msd-musicnn-1', 'model_version': '1',
        'artifact_hashes': {'musicnn/model.json': 'a' * 64, 'musicnn/group1-shard1of1.bin': 'b' * 64},
        'audio_attributes': attributes()}


def legacy_sample(*, run_id=None, point='thirty', relaxed=.1, aggressive=.9, **tags):
    base = {key: value for key, value in sample(run_id=run_id, point=point, **tags).items() if key != 'embedding'}
    traits = {key: {'score': value, 'per_patch': [value] * 3} for key, value in {
        'relaxed': relaxed, 'aggressive': aggressive, 'happy': .3, 'sad': .1,
        'arousal': 6.0, 'valence': 5.5}.items()}
    return {**base, 'traits': traits,
            'mood_versions': {key: '1' for key in ('relaxed', 'aggressive', 'happy', 'sad', 'deam')}}


def test_local_switch_defaults_off_and_explicit_environment_wins(tmp_path, monkeypatch):
    monkeypatch.delenv('YT_PLAYLIST_AUDIO_VIBES')
    monkeypatch.setattr(features, 'LOCAL_ENV', tmp_path / '.env.local')
    assert not features.audio_vibes_enabled()
    features.LOCAL_ENV.write_text('# Personal preview\nYT_PLAYLIST_AUDIO_VIBES=1\n')
    assert features.audio_vibes_enabled()
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '0')
    assert not features.audio_vibes_enabled()
    features.LOCAL_ENV.write_text('YT_PLAYLIST_AUDIO_VIBES=0\n')
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '1')
    assert features.audio_vibes_enabled()


def test_flag_gates_rating_ui_and_feedback_but_not_collection(audio_flag_store, monkeypatch):
    store = audio_flag_store
    with TestClient(create_app(store, lambda: {}, background_work=False),
                    base_url='http://127.0.0.1') as client:
        html = client.get('/').text
        assert 'audio-vibe-collection.js' in html
        assert 'data-audio-vibe-collection' in html
        assert 'audio-vibe-banner.css' not in html
        assert 'data-audio-vibe-banner' not in html
        assert 'data-vibe-choice=' not in html
        value = sample()
        statements = []
        store.conn.set_trace_callback(statements.append)
        response = client.post('/audio-vibes/samples', json=value)
        state = response.json()
        assert response.status_code == 200, state
        assert state['samples'] == [{'id': value['id'], 'point': value['point']}]
        assert 'feedback' not in state and 'choices' not in state and 'prediction' not in state
        assert client.get('/audio-vibes/runs/' + value['run_id']).json() == state
        assert client.post('/audio-vibes/runs', json={key: value[key] for key in
                           ('run_id', 'video_id', 'title', 'artist')}).status_code == 200
        assert client.post('/audio-vibes/feedback', json={}).status_code == 404
        assert client.post('/audio-vibes/failures', json={'run_id': value['run_id'],
            'point': value['point'], 'attempt': 1, 'phase': 'saving', 'message': 'Retry'}).status_code == 200
        assert client.get('/audio-vibes/runs/' + str(uuid4())).status_code == 200
        store.conn.set_trace_callback(None)
        assert not any('audio_taxonom' in sql for sql in statements)
        annotation_sql = [sql for sql in statements if 'audio_annotation' in sql]
        assert all("kind='playback'" in sql or "'playback'" in sql
                   or sql == 'UPDATE audio_annotations SET video_id=video_id WHERE 0' for sql in annotation_sql)
        monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '1')
        for path in ('/', '/playlists', '/charts'):
            response = client.get(path)
            assert response.status_code == 200
            html = response.text
            assert 'audio-vibe-collection.js' in html and 'data-audio-vibe-banner' in html
            assert 'href="/audio-preview"' not in html
            for key in home_vibe.PRESETS:
                assert f'data-vibe-choice="{key}"' in html and audio_vibe_prediction.ATTRIBUTE_LABELS[key] in html
            assert 'data-vibe-choice=""' not in html
        assert client.get('/audio-preview').status_code == 404
        from yt_playlist.web.routes.bridge import EXTENSION_ORIGINS
        for origin in EXTENSION_ORIGINS:
            assert client.post('/audio-vibes/samples', json=value, headers={'Origin': origin}).status_code == 200
            assert client.post('/audio-vibes/feedback', json={}, headers={'Origin': origin}).status_code == 403
            assert client.post('/now-playing/rate', json={}, headers={'Origin': origin}).status_code == 403
        for origin in ('chrome-extension://unknown', 'https://evil.example'):
            assert client.post('/audio-vibes/samples', json=value, headers={'Origin': origin}).status_code == 403
        assert client.post('/audio-vibes/samples', json=value, headers={
            'Origin': next(iter(EXTENSION_ORIGINS)), 'Host': 'evil.example'}).status_code == 400
        # A live dev process may own older route globals while Jinja reloads.
        del client.app.state.ctx.templates.env.globals['audio_vibes_enabled']
        assert client.get('/').status_code == 200


def test_samples_and_feedback_survive_reload_and_freeze_the_labeled_excerpts(store, monkeypatch):
    from yt_playlist.controllers.musical_profiles import MusicalProfiles

    def unexpected_publication(*args, **kwargs):
        pytest.fail('Audio feedback prepared a recording profile in the request')

    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '1')
    monkeypatch.setattr(MusicalProfiles, 'publish_recordings', unexpected_publication)
    store.settings.set_setting(home_vibe.SETTING, 'release')
    first = sample(electronic=.9, dance=.8)
    with TestClient(create_app(store, lambda: {}), base_url='http://127.0.0.1') as client:
        response = client.post('/audio-vibes/samples', json=first)
        assert response.status_code == 200, response.text
        state = response.json()
        assert {key: choice['label'] for key, choice in state['choices'].items()} == audio_vibe_prediction.LABELS
        assert {key: choice['attribute_label'] for key, choice in state['choices'].items()} == {
            'relax': 'Calm, soothing, unhurried', 'concentrate': 'Steady, absorbing, unobtrusive',
            'cruise': 'Easygoing, moderately lively, comfortable company',
            'energize': 'Driving, animated, propulsive', 'uplift': 'Positive, buoyant, encouraging',
            'release': 'Forceful, hard-hitting, cathartic'}
        assert state['choices']['release']['label'] == 'Let off steam'
        assert state['choices']['concentrate']['description'] == (
            'Supports concentration without repeatedly grabbing my attention.')
        assert state['samples'][0]['source_identity_verified'] is False
        assert state['samples'][0]['metadata_verified'] is False
        assert state['prediction']['sample_count'] == 1
        assert state['prediction']['ranking'] == []
        assert state['samples'][0]['audio_attributes'] == attributes()
        assert len(client.post('/audio-vibes/samples', json=first).json()['samples']) == 1
        conflicting = {**first, 'id': str(uuid4())}
        assert client.post('/audio-vibes/samples', json=conflicting).status_code == 409
        assert client.post('/audio-vibes/samples', json={**first, 'run_id': str(uuid4())}).status_code == 409
        label = {'run_id': first['run_id'], 'sample_ids': [first['id']], 'vibes': ['cruise', 'release'],
                 'taxonomy_version': audio_vibe_prediction.TAXONOMY_VERSION}
        assert client.post('/audio-vibes/feedback', json=label).status_code == 200
        second = sample(run_id=first['run_id'], point='middle', acoustic=.8)
        updated = client.post('/audio-vibes/samples', json=second).json()
        assert updated['prediction']['sample_count'] == 2
        assert updated['feedback']['sample_ids'] == [first['id']]
        assert updated['feedback']['prediction']['sample_count'] == 1
        # Clicking an active choice again must also persist removal of the last
        # label. An empty selection is not an automatic negative judgment.
        cleared = client.post('/audio-vibes/feedback', json={**label, 'vibes': []})
        assert cleared.status_code == 200
        assert cleared.json()['feedback']['vibes'] == []
        for mutation in ({'vibes': ['']}, {'vibes': ['focus']}, {'vibes': ['bright']},
                         {'vibes': ['unwind']}, {'vibes': ['gentle']}, {'vibes': ['boost']},
                         {'vibes': ['intense']}, {'vibes': ['move']}, {'vibes': ['relax', 'relax']},
                         {'taxonomy_version': 'old'}, {'vibe': 'move'}):
            assert client.post('/audio-vibes/feedback', json={**label, **mutation}).status_code == 422
        third = sample(run_id=first['run_id'], point='two_thirds')
        complete = client.post('/audio-vibes/samples', json=third).json()
        assert complete['prediction']['sample_count'] == 3
        assert complete['prediction']['aggregation'] == 'ordered_arc'
        assert complete['prediction']['ranking'] == []
        assert complete['prediction']['individual_models'] == {}
        assert 'dimensions' not in complete['prediction']
        assert complete['prediction']['recommendation_adoption'] is False
        assert client.post('/audio-vibes/feedback', json={**label,
            'sample_ids': [second['id'], first['id'], third['id']], 'vibes': ['relax', 'cruise']}).status_code == 200
        foreign = sample(point='two_thirds')
        client.post('/audio-vibes/samples', json=foreign)
        assert client.post('/audio-vibes/feedback', json={**label, 'sample_ids': [foreign['id']]}).status_code == 409
        assert client.post('/audio-vibes/feedback', json={**label, 'sample_ids': [first['id']] * 2}).status_code == 409
        assert client.post('/audio-vibes/samples', json={**second, 'id': str(uuid4()),
            'point': 'two_thirds', 'target_seconds': 160.0, 'position_seconds': 160.1,
            'video_id': 'another_song'}).status_code == 409
    with TestClient(create_app(store, lambda: {}), base_url='http://127.0.0.1') as client:
        state = client.get('/audio-vibes/runs/' + first['run_id']).json()
        assert len(state['samples']) == 3
        assert state['feedback']['vibes'] == ['relax', 'cruise']
        assert state['feedback']['taxonomy_version'] == audio_vibe_prediction.TAXONOMY_VERSION
        assert state['feedback']['prediction']['sample_count'] == 3
        assert set(state['feedback']['sample_ids']) == {first['id'], second['id'], third['id']}
    assert store.settings.get_setting(home_vibe.SETTING) == 'release'
    key = store.tracks.identity_key_for_video(first['video_id'])
    assert not store.musical_profiles.by_keys([key] if key else [])


def test_embedding_only_capture_and_previous_format_retry(audio_flag_store, monkeypatch):
    from tests.audio_model_support import enable_models
    from tests.test_audio_vibe_cruise import samples

    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '1')
    enable_models(monkeypatch)
    store = audio_flag_store
    compatible = samples()[0]
    provenance = {key: compatible[key] for key in ('embedding', 'model_version', 'artifact_hashes')}
    previous = {**legacy_sample(), 'capture_reason': 'scheduled'}
    store.audio_vibes.save_sample(previous, 1)
    previous_prediction = historical_prediction.predict([previous], use_model=False, require_complete=False)
    store.audio_vibes.save_feedback(previous['run_id'], [previous['id']], ['release'],
                                    audio_vibe_prediction.TAXONOMY_VERSION, previous_prediction, 2)
    new = {**sample(), **provenance}

    with TestClient(create_app(store, lambda: {}, background_work=False), base_url='http://127.0.0.1') as client:
        legacy = client.get('/audio-vibes/runs/' + previous['run_id']).json()
        assert legacy['samples'] == [previous]
        assert legacy['prediction'] is None
        assert legacy['feedback']['prediction'] == previous_prediction
        assert client.post('/audio-vibes/samples', json=previous).status_code == 422
        for mutation in ({'embedding': None}, {'artifact_hashes': {}}, {'traits': previous['traits']},
                         {'mood_versions': None}, {'analysed_seconds': 10.0}):
            assert client.post('/audio-vibes/samples', json={**new, **mutation}).status_code == 422
        accepted = client.post('/audio-vibes/samples', json=new)
        assert accepted.status_code == 200, accepted.text
        state = accepted.json()
        assert state['samples'] == [{**new, 'capture_reason': 'scheduled'}]
        assert set(state['prediction']['individual_models']) == set(audio_vibe_prediction.LABELS)
        for result in state['prediction']['individual_models'].values():
            excerpt, = result['excerpts']
            assert excerpt['sample_id'] == new['id']
            assert excerpt['score'] == result['score']
        label = {'run_id': new['run_id'], 'sample_ids': [new['id']], 'vibes': ['release'],
                 'taxonomy_version': state['taxonomy_version']}
        frozen = client.post('/audio-vibes/feedback', json=label).json()['feedback']
        assert frozen['prediction'] == state['prediction']

        # A previous build also sent embeddings alongside its mood outputs.
        later = {**sample(run_id=new['run_id'], point='middle'), **provenance}
        updated = client.post('/audio-vibes/samples', json=later).json()
        assert updated['prediction']['sample_count'] == 2
        assert updated['feedback'] == frozen


def test_feedback_route_preserves_withdrawal_and_explicit_empty_after_restart(
        feedback_restart_store, monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '1')
    store = feedback_restart_store
    path = store._db_path
    run = str(uuid4())
    empty_sample = sample()
    values = [sample(run_id=run, point=point) for point in ('thirty', 'middle', 'two_thirds')]

    def latest(run_id):
        return audio_annotations.latest(store.conn, run_id, kind='session',
                                        taxonomy_version=audio_vibe_prediction.TAXONOMY_VERSION)

    try:
        with (reuse_reporting_reader(store, monkeypatch),
              TestClient(create_app(store, lambda: {}), base_url='http://127.0.0.1') as client):
            for value in (*values, empty_sample):
                response = client.post('/audio-vibes/samples', json=value)
                assert response.status_code == 200, response.text
            answer = {'run_id': run, 'sample_ids': [value['id'] for value in values],
                      'vibes': ['cruise'], 'taxonomy_version': audio_vibe_prediction.TAXONOMY_VERSION}
            response = client.post('/audio-vibes/feedback', json=answer)
            assert response.status_code == 200, response.text
            first = latest(run)
            frozen = first
            assert frozen['state'] == 'labeled' and frozen['archive']['prediction'] is not None
            response = client.post('/audio-vibes/feedback', json={**answer, 'vibes': []})
            assert response.status_code == 200, response.text
            assert response.json()['feedback']['vibes'] == []
            cleared = latest(run)
            assert cleared['state'] == 'withdrawn'
            assert cleared['supersedes_id'] == first['id']
            assert audio_annotations.read(store.conn, first['id']) == frozen
            withdrawn = cleared
            assert withdrawn['sample_ids'] == frozen['sample_ids']
            assert withdrawn['archive']['prediction'] == frozen['archive']['prediction'] and withdrawn['vibes'] == []
            # An initial empty submission has different meaning from clearing.
            response = client.post('/audio-vibes/feedback', json={**answer,
                'run_id': empty_sample['run_id'], 'sample_ids': [empty_sample['id']], 'vibes': []})
            assert response.status_code == 200, response.text
            assert latest(empty_sample['run_id'])['state'] == 'empty'
        store.conn.close()
        store = Store(path)
        store.init_schema()
        assert latest(run)['id'] == cleared['id'] and latest(run)['state'] == 'withdrawn'
        assert latest(empty_sample['run_id'])['state'] == 'empty'
        assert audio_annotations.read(store.conn, first['id']) == frozen
        with (reuse_reporting_reader(store, monkeypatch),
              TestClient(create_app(store, lambda: {}), base_url='http://127.0.0.1') as client):
            assert client.get('/audio-vibes/runs/' + run).json()['feedback']['vibes'] == []
            # Repeated clear submissions must not turn a withdrawal into empty.
            assert client.post('/audio-vibes/feedback', json={**answer, 'vibes': []}).status_code == 200
            retry = latest(run)
            assert retry['state'] == 'withdrawn'
            assert retry['id'] == cleared['id'], 'An identical retry must preserve the withdrawal revision'
            assert retry == withdrawn
    finally:
        store.conn.close()


def test_failures_are_bounded_metadata_and_reach_app_logs(store, monkeypatch, caplog):
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '1')
    value = {'run_id': str(uuid4()), 'point': 'thirty', 'attempt': 2,
             'phase': 'analysing', 'message': 'Tab-local analysis timed out.'}
    with TestClient(create_app(store, lambda: {}), base_url='http://127.0.0.1') as client:
        assert client.post('/audio-vibes/failures', json=value).json() == {'recorded': True}
        assert value['run_id'] in caplog.text and value['message'] in caplog.text
        assert client.post('/audio-vibes/failures', json={**value, 'attempt': 10}).status_code == 200
        for mutation in ({'pcm': [0.1]}, {'attempt': 10001}, {'message': 'x' * 513}, {'phase': 'anything'}):
            assert client.post('/audio-vibes/failures', json={**value, **mutation}).status_code == 422
    assert not store.audio_vibes.repository.sample_conflicts(value['run_id'], None)


@pytest.mark.parametrize('mutation', [
    {'pcm': 'raw audio must not be accepted'}, {'source_identity_verified': True},
    {'recommendation_adoption': True}, {'audio_transferred_to_app': True},
    {'analysis_location': 'app_tab'}, {'position_seconds': 50.0},
    {'target_seconds': 15.0, 'position_seconds': 15.0}, {'point': 'elsewhere'},
    {'duration_seconds': 35.0}, {'tags': {'metal': 1.0}}, {'traits': {}},
    {'mood_versions': {}}, {'artifact_hashes': {'model': 'unverified'}},
])
def test_collection_rejects_audio_unbounded_or_inconsistent_metadata(store, monkeypatch, mutation):
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '1')
    value = {**sample(), **mutation}
    with TestClient(create_app(store, lambda: {}), base_url='http://127.0.0.1') as client:
        assert client.post('/audio-vibes/samples', json=value).status_code == 422
    assert not store.audio_vibes.repository.sample_conflicts(value['run_id'], value['id'])


def test_collection_rejects_nonfinite_inconsistent_patches_and_large_requests(store, monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '1')
    value = sample()
    with TestClient(create_app(store, lambda: {}), base_url='http://127.0.0.1') as client:
        value['embedding']['patches'] = 2
        assert client.post('/audio-vibes/samples', json=value).status_code == 422
        value = sample()
        value['embedding']['values'][0] = float('nan')
        assert client.post('/audio-vibes/samples', content=json.dumps(value)).status_code == 422
        assert client.post('/audio-vibes/samples', content=' ' * 65537).status_code == 413


def test_replacement_provenance_and_attribute_validation(store, monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '1')
    with TestClient(create_app(store, lambda: {}), base_url='http://127.0.0.1') as client:
        value = {**sample(), 'capture_reason': 'catch_up', 'position_seconds': 75.0}
        saved = client.post('/audio-vibes/samples', json=value)
        assert saved.status_code == 200, saved.text
        assert saved.json()['samples'][0]['capture_reason'] == 'catch_up'
        assert saved.json()['samples'][0]['audio_attributes']['values']['tempo_bpm'] == 124
        assert client.post('/audio-vibes/samples', json={**sample(),
            'capture_reason': 'catch_up', 'position_seconds': 29.0}).status_code == 422
        for key, bad in [('pcm', [0.1]), ('tempo_bpm', 400.0), ('integrated_lufs', float('inf')),
                         ('peak', -1.0), ('bark_loudness', 'loud')]:
            invalid = sample()
            invalid['audio_attributes']['values'][key] = bad
            assert client.post('/audio-vibes/samples', content=json.dumps(invalid)).status_code == 422
        # Old local extension results remain readable, without fabricating measurements.
        legacy = sample()
        del legacy['audio_attributes']
        assert client.post('/audio-vibes/samples', json=legacy).json()['samples'][0]['audio_attributes'] is None


def heuristic_prediction(samples):
    """Explicit offline baseline; production exposes independent specialists."""
    return historical_prediction.predict(samples, use_model=False)


def test_vibes_are_independent_cross_genre_targets_and_require_three_samples():
    club = legacy_sample(electronic=.95, House=.9, dance=.8)
    metal = legacy_sample(metal=.95, dance=.8, **{'heavy metal': .9})
    assert heuristic_prediction([club]) is None
    assert heuristic_prediction([club, metal]) is None
    assert heuristic_prediction([club] * 3)['ranking'] == heuristic_prediction([metal] * 3)['ranking']
    assert heuristic_prediction([club] * 3)['vibes'] == ['release']
    # Positive tone selects uplift separately from energy and force.
    high_energy = []
    for tone in (2.0, 8.0):
        value = legacy_sample(aggressive=.1)
        value['traits']['arousal'] = {'score': 8.0, 'per_patch': [8.0] * 3}
        value['traits']['valence'] = {'score': tone, 'per_patch': [tone] * 3}
        happy = .1 if tone == 2 else .9
        value['traits']['happy'] = {'score': happy, 'per_patch': [happy] * 3}
        high_energy.append(heuristic_prediction([value] * 3))
    assert high_energy[0]['vibes'] == ['energize']
    assert set(high_energy[1]['vibes']) == {'energize', 'uplift'}
    for target in ('energize', 'release'):
        assert next(r['score'] for r in high_energy[0]['ranking'] if r['vibe'] == target) == next(
            r['score'] for r in high_energy[1]['ranking'] if r['vibe'] == target)
    assert high_energy[0]['dimensions']['emotional_tone']['values'][0] < high_energy[1]['dimensions']['emotional_tone']['values'][0]
    quiet = legacy_sample(relaxed=1.0, aggressive=0.0, dance=.9)
    quiet['traits']['arousal'] = {'score': 3.0, 'per_patch': [3.0] * 3}
    prediction = heuristic_prediction([quiet] * 3)
    assert 'relax' in prediction['vibes'] and 'release' not in prediction['vibes']
    assert prediction['calibrated'] is False
    assert {row['vibe'] for row in prediction['ranking']} == set(home_vibe.PRESETS)
    heavy = legacy_sample(aggressive=1.0)
    heavy['traits']['arousal'] = {'score': 2.0, 'per_patch': [2.0] * 3}
    assert heuristic_prediction([heavy] * 3)['vibes'] == ['release']
    # Cruise has a genuine measured middle, rather than another name for calm.
    moderate = legacy_sample(relaxed=.5, aggressive=.1)
    moderate['traits']['arousal'] = {'score': 5.0, 'per_patch': [5.0] * 3}
    prediction = heuristic_prediction([moderate] * 3)
    assert prediction['vibes'] == ['cruise']


def test_every_complete_song_gets_a_best_guess_even_when_all_fits_are_weak():
    value = legacy_sample(relaxed=.3, aggressive=.55)
    for key, score in {'happy': .2, 'sad': .6, 'arousal': 5.8}.items():
        value['traits'][key] = {'score': score, 'per_patch': [score] * 3}
    assert heuristic_prediction([value] * 2) is None
    prediction = heuristic_prediction([value] * 3)
    assert all(row['score'] < historical_prediction.MATCH_THRESHOLD for row in prediction['ranking'])
    assert prediction['selection_method'] == 'best_available'
    assert prediction['vibe'] == prediction['ranking'][0]['vibe']
    assert prediction['vibes'] == [prediction['vibe']]
    assert prediction['label'] == home_vibe.PRESETS[prediction['vibe']]['label']
    assert prediction['calibrated'] is False


def arc_sample(point, energy, force=.1):
    value = legacy_sample(point=point, relaxed=1 - energy, aggressive=force)
    value['traits']['arousal'] = {'score': 1 + 8 * energy, 'per_patch': [1 + 8 * energy] * 3}
    return value


def target_score(prediction, target):
    return next(row['score'] for row in prediction['ranking'] if row['vibe'] == target)


def test_offline_cruise_uses_median_excerpt_fit_for_a_building_track():
    points = ('thirty', 'middle', 'two_thirds')
    steady = heuristic_prediction([arc_sample(point, .5) for point in points])
    building = heuristic_prediction([arc_sample(point, energy) for point, energy in zip(points, (0, .5, 1))])
    # The two tracks have the same mean features and share a moderate excerpt.
    # Score each excerpt before taking the median so the build scores lower.
    assert steady['vibe'] == 'cruise'
    assert building['vibe'] == 'energize'
    cruise = next(row for row in building['ranking'] if row['vibe'] == 'cruise')
    assert cruise['rule'] == 'middle_excerpt'
    assert cruise['score'] == round(median(cruise['excerpt_scores']), 5)
    assert round(max(cruise['excerpt_scores']), 5) == target_score(steady, 'cruise')
    assert cruise['score'] < target_score(steady, 'cruise')
    assert building['aggregation'] == 'ordered_arc'
    assert building['dimensions']['intensity']['values'] == [0, .5, 1]
    assert building['dimensions']['intensity']['shape'] == 'rising'


def test_arc_distinguishes_build_fade_and_isolated_peak_with_the_same_values():
    points = ('thirty', 'middle', 'two_thirds')
    predictions = [heuristic_prediction([arc_sample(point, energy)
        for point, energy in zip(points, energies)])
        for energies in ((0, .5, 1), (1, .5, 0), (0, 1, 0), (1, 0, 1))]
    build, fade, peak, dip = predictions
    assert [value['dimensions']['intensity']['shape'] for value in predictions] == ['rising', 'falling', 'peak', 'dip']
    assert target_score(build, 'energize') > target_score(fade, 'energize')
    assert target_score(peak, 'energize') == 0
    assert peak['dimensions']['intensity']['maximum'] == 1
    assert peak['dimensions']['intensity']['steps'] == [1, -1]
    assert dip['dimensions']['intensity']['steps'] == [-1, 1]
    assert build['dimensions']['intensity']['net_change'] == 1
    assert fade['dimensions']['intensity']['net_change'] == -1


def test_forceful_middle_passage_is_retained_without_labeling_the_song_relaxed():
    values = [arc_sample(point, energy, force) for point, energy, force in (
        ('thirty', .1, .1), ('middle', .9, .9), ('two_thirds', .1, .1))]
    prediction = heuristic_prediction(values)
    assert prediction['vibe'] == 'release'
    assert 'relax' not in prediction['vibes']
    assert prediction['dimensions']['aggression']['shape'] == 'peak'
    release = next(row for row in prediction['ranking'] if row['vibe'] == 'release')
    assert release['score'] == pytest.approx(.9)
    assert release['rule'] == 'peak_excerpt'
    assert release['excerpt_scores'][1] > release['excerpt_scores'][0]


def test_arc_uses_actual_positions_and_keeps_replacement_timing_and_excerpt_ids():
    early = arc_sample('middle', .1)
    later = arc_sample('two_thirds', .5)
    replacement = arc_sample('thirty', .9)
    replacement.update(position_seconds=215.0, capture_reason='catch_up')
    prediction = heuristic_prediction([replacement, later, early])
    assert prediction == heuristic_prediction([early, replacement, later])
    arc = prediction['arc']
    assert arc['scope'] == 'sampled_excerpts'
    assert [row['sample_id'] for row in arc['excerpts']] == [early['id'], later['id'], replacement['id']]
    assert [row['point'] for row in arc['excerpts']] == ['middle', 'two_thirds', 'thirty']
    assert arc['excerpts'][-1]['target_seconds'] == 30
    assert arc['excerpts'][-1]['position_seconds'] == 215
    assert arc['excerpts'][-1]['capture_reason'] == 'catch_up'
    assert [row['gap_seconds'] for row in arc['transitions']] == pytest.approx([40, 54.9])
    assert arc['transitions'][0]['changes']['intensity'] == pytest.approx(.4)
    assert prediction['dimensions']['intensity']['shape'] == 'rising'
    assert prediction['sample_count'] == 3


def test_changing_labels_preserves_original_prediction_across_heuristic_versions(store):
    first = sample()
    values = [first] + [sample(run_id=first['run_id'], point=point) for point in ('middle', 'two_thirds')]
    for value in values:
        store.audio_vibes.save_sample(value, 1)
    ids = [value['id'] for value in values]
    original = {'version': 'audio-vibe-preview-5', 'vibe': 'release', 'sample_count': 3,
                'dimensions': {'intensity': .6}}
    capture = AudioCapture(store.audio_vibes, publication=store._lock, enabled=lambda: False,
                           now=iter((2, 3)).__next__, predict=lambda samples, **kwargs: original)
    capture.feedback(first['run_id'], ids, ['release'], audio_vibe_prediction.TAXONOMY_VERSION)
    capture.predict = lambda samples, **kwargs: {'version': 'new-version', 'vibe': 'energize'}
    capture.feedback(first['run_id'], ids[::-1], ['energize'], audio_vibe_prediction.TAXONOMY_VERSION)
    feedback = store.audio_vibes.feedback(first['run_id'])
    assert feedback['vibes'] == ['energize']
    assert feedback['prediction'] == original


def test_feedback_without_analysis_keeps_song_and_observation_frozen(store, monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '1')
    run_id = str(uuid4())
    with TestClient(create_app(store, lambda: {}), base_url='http://127.0.0.1') as client:
        playback = {'run_id': run_id, 'video_id': 'no-analysis', 'title': 'Unanswered song', 'artist': 'Artist'}
        assert client.post('/audio-vibes/runs', json=playback).status_code == 200
        label = {'run_id': run_id, 'sample_ids': [], 'vibes': ['relax'],
                 'taxonomy_version': 'audio-session-targets-1'}
        response = client.post('/audio-vibes/feedback', json=label)
        assert response.status_code == 200
        frozen = response.json()['feedback']
        assert frozen['prediction'] is None and frozen['sample_ids'] == []
        value = sample(run_id=run_id)
        value.update(video_id='no-analysis')
        response = client.post('/audio-vibes/samples', json=value)
        assert response.status_code == 200
        assert response.json()['feedback'] == frozen
        assert client.post('/audio-vibes/runs', json={**playback, 'video_id': 'other'}).status_code == 409
        assert client.post('/audio-vibes/feedback', json={**label, 'run_id': str(uuid4())}).status_code == 409
        response = client.post('/audio-vibes/feedback', json={**label, 'vibes': ['cruise']})
        assert response.json()['feedback']['vibes'] == ['cruise']
        assert response.json()['feedback']['sample_ids'] == []
        assert client.get('/audio-vibes/runs/' + run_id).json()['playback']['title'] == 'Unanswered song'
    # An absent prediction is also a frozen observation across policy versions.
    capture = AudioCapture(store.audio_vibes, publication=store._lock, enabled=lambda: False,
                           now=lambda: 10, predict=lambda samples, **kwargs: {'version': 'later-policy'})
    capture.feedback(run_id, [], ['relax'], 'audio-session-targets-1')
    assert store.audio_vibes.feedback(run_id)['prediction'] is None


@pytest.mark.parametrize('previous_labels', [['relax', 'cruise'], []])
def test_replay_restores_latest_exact_video_answer_without_copying_or_changing_it(store, monkeypatch, previous_labels):
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '1')
    first, latest, unrelated, replay = [str(uuid4()) for _ in range(4)]
    store.audio_vibes.save_playback(first, 'repeat-song', 'Song', 'Artist', 1)
    store.audio_vibes.save_feedback(first, [], ['release'], audio_vibe_prediction.TAXONOMY_VERSION, None, 2)
    # Collection supplies the exact playback identity before the new judgment.
    value = sample(run_id=latest)
    value['video_id'] = 'repeat-song'
    store.audio_vibes.save_sample(value, 3)
    store.audio_vibes.save_feedback(latest, [value['id']], previous_labels,
                                    audio_vibe_prediction.TAXONOMY_VERSION, None, 4)
    store.audio_vibes.save_playback(unrelated, 'another-song', 'Song', 'Artist', 5)
    store.audio_vibes.save_feedback(unrelated, [], ['energize'], audio_vibe_prediction.TAXONOMY_VERSION, None, 6)
    frozen = store.audio_vibes.feedback(latest)
    with TestClient(create_app(store, lambda: {}), base_url='http://127.0.0.1') as client:
        response = client.get(f'/audio-vibes/runs/{replay}?video_id=repeat-song')
        assert response.status_code == 200
        state = response.json()
        assert state['previous_feedback'] == {'run_id': latest, **frozen}
        assert state['feedback'] is None and state['samples'] == []
        assert store.audio_vibes.feedback(replay) is None
        assert store.audio_vibes.playback(replay) is None, 'Looking up an earlier answer must be read-only'
        body = {'run_id': replay, 'video_id': 'repeat-song', 'title': 'Song', 'artist': 'Artist'}
        assert client.post('/audio-vibes/runs', json=body).json()['previous_feedback'] == {'run_id': latest, **frozen}
        # A real playback's identity overrides a conflicting caller-supplied hint.
        assert client.get(f'/audio-vibes/runs/{replay}?video_id=another-song').json()['previous_feedback']['run_id'] == latest
        answer = {'run_id': replay, 'sample_ids': [], 'vibes': ['concentrate'],
                  'taxonomy_version': audio_vibe_prediction.TAXONOMY_VERSION}
        state = client.post('/audio-vibes/feedback', json=answer).json()
        assert state['feedback']['vibes'] == ['concentrate']
        assert state['previous_feedback'] is None
        assert store.audio_vibes.feedback(latest) == frozen


def test_previous_answer_lookup_ignores_earlier_taxonomies(store):
    earlier, current = str(uuid4()), str(uuid4())
    store.audio_vibes.save_playback(current, 'exact-song', 'Song', 'Artist', 1)
    store.audio_vibes.save_feedback(current, [], ['cruise'], audio_vibe_prediction.TAXONOMY_VERSION, None, 2)
    store.audio_vibes.save_playback(earlier, 'exact-song', 'Song', 'Artist', 3)
    store.audio_vibes.save_feedback(earlier, [], ['gentle'], 'audio-feedback-presets-1', None, 4)
    assert store.audio_vibes.latest_feedback('exact-song', exclude_run_id=str(uuid4()))['run_id'] == current
    assert store.audio_vibes.latest_feedback('unknown-song', exclude_run_id=current) is None


def test_sampler_bounds_late_captures_preserves_spacing_and_deduplicates_reloads():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for scheduling checks')
    script = r"""
import assert from 'node:assert/strict';
import './extension/worker/audio_sampler.js';
const {AudioVibeSampler,samplingPoints,sampleMetadata}=globalThis.TuneConsoleAudioSampler;
let now=1000000,position=0,playing={video_id:'song',title:'Song',duration:null,paused:false};
let captures=0,changes=[],collected=[],cached=null;
const session={port:{},current:null,validPlaying:()=>playing.paused?null:{...playing,position},
 start(){this.current={};captures++},check(){return true},stop(){this.current=null}};
const opts={session,playback:()=>({...playing,position}),clock:()=>now,
 save:value=>{cached=structuredClone(value)},changed:value=>changes.push(structuredClone(value)),result:value=>collected.push(value)};
const sampler=new AudioVibeSampler(opts);
sampler.tick(); assert.equal(captures,0);
position=29.9;sampler.tick();assert.equal(captures,0);
position=30;sampler.tick();assert.equal(captures,1);
sampler.tick();assert.equal(captures,1);
session.current=null;
sampler.tick();assert.equal(captures,1);
now+=5000;position=35;playing.paused=true;sampler.tick();assert.equal(captures,1);
playing.paused=false;sampler.tick();assert.equal(captures,2);
assert.equal(sampler.active.reason,'catch_up');
// Mark success exactly as the response handler does; never duplicate a saved point.
sampler.active=null;session.current=null;sampler.run.points.thirty='saved';sampler.persist();
assert.equal(cached.duration,null,'unknown full length still permits the first excerpt');
// Full-song metadata may arrive after collection starts or the worker restarts.
playing.duration=240;
const resumed=new AudioVibeSampler({...opts,cached});resumed.tick();assert.equal(captures,2);
assert.equal(resumed.run.id,cached.id);
assert.equal(resumed.run.duration,240);
assert.equal(resumed.run.points.thirty,'saved','new length must not repeat a completed excerpt');
position=30;resumed.tick();assert.equal(captures,2);
// A seek cannot turn distant scheduled points into clustered replacement audio.
position=170;resumed.tick();assert.equal(captures,3);assert.equal(resumed.active.point.key,'two_thirds');
assert.equal(resumed.run.points.middle,'missed');
resumed.tick();assert.equal(captures,3);
resumed.active=null;session.current=null;resumed.run.points.two_thirds='saved';
position=185;resumed.tick();assert.equal(captures,3);
position=239;resumed.tick();assert.equal(captures,3);
playing={...playing,video_id:'new_song'};resumed.tick();
assert.equal(resumed.run.points.thirty,'too_short');assert.equal(captures,3,'never capture past the end');
position=36;resumed.run.points={};resumed.tick();assert.equal(captures,4);
assert.equal(resumed.active.reason,'catch_up');
// Keep recovering beyond three failures, with backoff and no tight loop.
const beforeRetries=captures;
for(let i=0;i<5;i++) {
  session.current=null;resumed.tick();resumed.tick();
  assert.equal(captures,beforeRetries+i);
  now+=31000;resumed.tick();
}
assert.equal(resumed.run.attempts.thirty,6);
assert.equal(captures,beforeRetries+5);
// Finish the old song's immutable excerpt even after playback moves on.
const oldRun=resumed.run;
session.current.analysing=true;
playing={...playing,video_id:'after_analysis'};position=0;resumed.tick();
assert.equal(resumed.active.run,oldRun);
resumed.completed({observed_playback:{video_id:oldRun.video_id},song_position_at_start:35,
 prediction:{analysed_seconds:10,scores:{},bundle:{files:[]},embedding:{values:[]}}});
assert.equal(collected.at(-1).run_id,oldRun.id);
assert.notEqual(resumed.run.id,oldRun.id);
session.current=null;
assert.equal(samplingPoints(null).length,1);
assert.deepEqual(samplingPoints(240).map(p=>p.seconds),[30,120,160]);
assert.deepEqual(samplingPoints(45).map(p=>p.seconds),[30]);
assert.deepEqual(samplingPoints(60).map(p=>p.seconds),[30,40]);
// A continuous native media timeline is diagnostic context, not song position.
const metadata={observed_playback:{video_id:'song'},song_position_at_start:30.25,
  source_position_at_start:1722.25,observed_position_at_start:2,
  prediction:{analysed_seconds:10,scores:{},bundle:{files:[]},embedding:{values:Array(200).fill(.1)}}};
const context={run:{id:'clock-run'},point:{key:'thirty',seconds:30},duration:195};
const excerpt=sampleMetadata(metadata,context);
assert.equal(excerpt.position_seconds,30.25);
assert.equal(excerpt.source_position_seconds,1722.25);
assert.equal(excerpt.capture_reason,'scheduled');
metadata.prediction.embedding={version:'musicnn-embedding-1',values:Array(200).fill(-.25)};
assert.deepEqual(sampleMetadata(metadata,context).embedding,metadata.prediction.embedding);
delete metadata.song_position_at_start;
metadata.observed_position_at_start=31;
assert.equal(sampleMetadata(metadata,context).position_seconds,31,
  'an older extension cannot pass raw media time off as song position');
// A synchronous port failure also consumes an attempt and respects backoff.
let disconnectedStarts=0;
position=40;playing={...playing,video_id:'disconnected_song'};
const disconnected={...session,start(){disconnectedStarts++},current:null};
const recovering=new AudioVibeSampler({...opts,session:disconnected,cached:null});
for(let i=0;i<6;i++) {
  recovering.tick();recovering.tick();assert.equal(disconnectedStarts,i+1);now+=31000;
}
assert.equal(disconnectedStarts,6);
assert.equal(recovering.run.attempts.thirty,6);
// The music tab can jump past a reservation before the worker sees a heartbeat.
// Validate actual completion times too, including after restoring saved state.
let nativePosition=0,nativeCount=0;
const nativeResults=[];
const nativeSession={port:{},current:null,
 validPlaying:()=>({video_id:'native-song',position:nativePosition,duration:60}),
 schedule(){this.current={};nativeCount++}};
const nativeOpts={session:nativeSession,
 playback:()=>({video_id:'native-song',position:nativePosition,duration:60}),clock:()=>now,
 save(){},changed(){},result:value=>nativeResults.push(value)};
let nativeSampler=new AudioVibeSampler(nativeOpts);
nativeSampler.tick();assert.equal(nativeCount,1);
nativeSampler.completed({...metadata,observed_playback:{video_id:'native-song'},song_position_at_start:40});
assert.equal(nativeResults.length,1);
nativeSampler.run.points.thirty='saved';nativeSession.current=null;
nativePosition=45;
nativeSampler=new AudioVibeSampler({...nativeOpts,cached:structuredClone(nativeSampler.run)});
nativeSampler.tick();assert.equal(nativeCount,2);
nativeSampler.completed({...metadata,observed_playback:{video_id:'native-song'},song_position_at_start:45});
assert.equal(nativeSampler.run.points.two_thirds,'missed','overlapping actual windows are not new observations');
assert.equal(nativeResults.length,1);
nativeSession.current=null;nativePosition=0;
nativeSampler=new AudioVibeSampler(nativeOpts);nativeSampler.tick();
nativeSampler.completed({...metadata,observed_playback:{video_id:'native-song'},song_position_at_start:55});
assert.equal(nativeSampler.run.points.thirty,'missed','late native reservations are not accepted');
assert.equal(nativeResults.length,1);
// Exercise the actual extension owner with durable storage and HTTP failures.
// No app port is necessary to schedule, retain or deliver a completed sample.
await import('./extension/worker/audio_collection.js');
const {createAudioCollection}=globalThis.TuneConsoleAudioCollection;
const key='tuneconsole.audio-collection.1',saved={},sampleRequests=[],accepted=new Set();
let offline=true,loseAcknowledgement=false,wrongReceipt=false,storageFailure=false;
let interruptedSnapshot;
const storage={get:async()=>structuredClone(saved),set:async value=>{
  if(storageFailure) throw Error('storage unavailable');Object.assign(saved,structuredClone(value));
  const {run,outbox}=saved[key];
  if(run?.points.thirty==='saving' && !outbox.length && run.excerpts?.thirty)
    interruptedSnapshot ??= structuredClone(saved[key]);
}};
const settle=async()=>{for(let i=0;i<20;i++) await new Promise(resolve=>setImmediate(resolve))};
function owner() {
  const jobs=[];
  let receive;
  const capture={allowed:()=>true,
    openCollection(fn){receive=fn;queueMicrotask(()=>fn({type:'ready'}));
      return {postMessage(value){if(value.type==='capture') jobs.push(value)},disconnect(){}}}};
  const worker=createAudioCollection({appOrigin:'http://127.0.0.1:8765',capture,storage,clock:()=>now,
    interval(){},fetcher:async(url,options)=>{
      const value=JSON.parse(options.body);
      if(url.endsWith('/failures')) return {ok:true,json:async()=>({ok:true})};
      assert.equal(url,'http://127.0.0.1:8765/audio-vibes/samples');
      assert(saved[key].outbox.some(item=>item.id===value.id),'persist before network delivery');
      sampleRequests.push(value);
      if(offline) throw Error('backend disconnected');
      accepted.add(value.id);
      if(loseAcknowledgement){loseAcknowledgement=false;throw Error('response lost after acceptance')}
      return {ok:true,json:async()=>({run_id:value.run_id,samples:[{id:wrongReceipt?'wrong-id':value.id,point:value.point}]})};
    }});
  return {worker,jobs,receive:data=>receive(data)};
}
let firstOwner=owner();await firstOwner.worker.loaded;await settle();
const frame={type:'now-heartbeat',videoId:'durable-song',title:'Durable song',artist:'Artist',
  paused:false,position:30,duration:240};
firstOwner.worker.observe(frame);await settle();
assert.equal(firstOwner.jobs.length,1);
const job=firstOwner.jobs[0];
firstOwner.receive({id:job.id,type:'analysing'});
firstOwner.receive({id:job.id,type:'result',result:{...metadata,song_position_at_start:30,
  analysis_location:'youtube_tab',audio_transferred_to_app:false}});
await settle();
assert.equal(saved[key].outbox.length,1);
const immutable=structuredClone(saved[key].outbox[0]);
assert(!('traits' in immutable) && !('mood_versions' in immutable));
assert.equal(immutable.embedding.values.length,200);
assert.equal(sampleRequests.length,1);
firstOwner.worker.tick();await settle();assert.equal(sampleRequests.length,1,'bounded retry backoff');
// A fresh worker restores the exact UUID; a lost successful response cannot
// create another sample and never removes an unacknowledged one.
offline=false;loseAcknowledgement=true;
let resumedOwner=owner();await resumedOwner.worker.loaded;await settle();
assert.equal(saved[key].outbox.length,1);
assert.deepEqual(saved[key].outbox[0],immutable);
assert.equal(accepted.size,1);
resumedOwner.worker.observe({...frame,position:31});await settle();
assert.equal(resumedOwner.jobs.length,0,'a queued point with a lost acknowledgement cannot be recaptured');
now+=60000;wrongReceipt=true;resumedOwner.worker.tick();await settle();
assert.equal(saved[key].outbox.length,1,'a different sample receipt is insufficient');
now+=60000;wrongReceipt=false;resumedOwner.worker.tick();await settle();
assert.equal(saved[key].outbox.length,0);
assert.equal(saved[key].run.points.thirty,'saved');assert.equal(accepted.size,1);
assert(sampleRequests.every(value=>value.id===immutable.id));
// An observer closing does not cancel capture.
resumedOwner.worker.observe({...frame,position:120});await settle();
assert.equal(resumedOwner.jobs.length,1);
const messages=[],disconnects=[],commands=[];
assert(resumedOwner.worker.connect({name:'tc-audio-collection',sender:{},
  postMessage:value=>messages.push(value),onDisconnect:{addListener:fn=>disconnects.push(fn)},
  onMessage:{addListener:fn=>commands.push(fn)}}));
disconnects[0]();resumedOwner.worker.tick();await settle();
assert.equal(resumedOwner.jobs.length,1,'document disconnect retains the same job');
// A worker restart recovers the interrupted point, without treating it as saved.
const interruptedOwner=owner();await interruptedOwner.worker.loaded;await settle();
assert.equal(saved[key].run.points.middle,'interrupted');
assert.deepEqual(saved[key].run.excerpts.thirty,{position_seconds:30,analysed_seconds:10});
// Restore the write just before queuing. Earlier workers could already have
// marked the point interrupted while leaving its undelivered interval behind.
assert.deepEqual(interruptedSnapshot.run.excerpts.thirty,{position_seconds:30,analysed_seconds:10});
for(const phase of ['saving','interrupted']) {
  saved[key]=structuredClone(interruptedSnapshot);
  saved[key].run.points.thirty=phase;
  const restartedOwner=owner();await restartedOwner.worker.loaded;await settle();
  assert.equal(saved[key].run.points.thirty,'interrupted');
  assert.equal(saved[key].run.excerpts.thirty,undefined);
  restartedOwner.worker.observe({...frame,position:31});await settle();
  assert.equal(restartedOwner.jobs.length,1);
  const replacementJob=restartedOwner.jobs[0],requestCount=sampleRequests.length;
  assert.equal(replacementJob.not_before,30);
  restartedOwner.receive({id:replacementJob.id,type:'result',result:{...metadata,song_position_at_start:31,
    analysis_location:'youtube_tab',audio_transferred_to_app:false}});
  await settle();
  assert.equal(sampleRequests.length,requestCount+1);
  assert.equal(sampleRequests.at(-1).run_id,interruptedSnapshot.run.id);
  assert.equal(sampleRequests.at(-1).position_seconds,31);
  assert.equal(saved[key].run.points.thirty,'saved');
  assert.deepEqual(saved[key].run.excerpts.thirty,{position_seconds:31,analysed_seconds:10});
}
// Legacy app outboxes transfer only after extension storage acknowledges them.
saved[key]={run:null,outbox:[],recent:[]};offline=true;
const backlogOwner=owner();await backlogOwner.worker.loaded;await settle();
const replies=[],restoreCommands=[];
backlogOwner.worker.connect({name:'tc-audio-collection',sender:{},postMessage:value=>replies.push(value),
  onDisconnect:{addListener(){}},onMessage:{addListener:fn=>restoreCommands.push(fn)}});
const legacy=Array.from({length:12},()=>({...immutable,id:crypto.randomUUID()}));
storageFailure=true;
await restoreCommands[0]({type:'restore',samples:legacy});await settle();
assert(!replies.some(value=>value.type==='restored'),'no acknowledgement before durable storage');
storageFailure=false;
await restoreCommands[0]({type:'restore',samples:legacy});await settle();
assert.equal(replies.find(value=>value.type==='restored').ids.length,12);
assert.equal(saved[key].outbox.length,12);
backlogOwner.worker.observe({...frame,videoId:'new-song',title:'New song'});await settle();
assert.equal(saved[key].run.video_id,'new-song','identity advances while sample delivery is backed up');
assert.equal(backlogOwner.jobs.length,0,'a full durable queue prevents further capture');
const earlier = () => replies.at(-1).recent.find(run=>run.id===immutable.run_id);
assert.equal(earlier().sampling_complete,true,'the previous song will collect no new checks');
assert.equal(earlier().points.thirty,'saving','the previous song still has an undelivered check');
offline=false;now+=60000;backlogOwner.worker.tick();await settle();
assert.equal(saved[key].outbox.length,0);
assert.equal(earlier().points.thirty,'saved','retain acknowledgment for the receiving card');
"""
    result = subprocess.run([node, '--input-type=module', '-e', script],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
