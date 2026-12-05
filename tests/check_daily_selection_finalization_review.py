"""Observe actual chronological fits through scheduled choices and reopening."""
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Event, get_ident

import numpy as np
import pytest
from fastapi.testclient import TestClient

from tests.check_model_preparation_finalization_review import scheduled_models
from tests.check_recurring_choices_finalization_review import scheduled_choices
from tests.rec.test_daily_model_selection import _seed_catalog, _seed_library
from tests.store_fixture_support import bounded_consumer_schema, native_sql_calls, without_query_timing
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.core.store import Store
from yt_playlist.rec import daily_model_selection as daily, model_setup
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema(()) as schema:
        yield schema


@pytest.mark.parametrize('intervening_metadata', [False, True], ids=['quiet', 'metadata-arrival'])
def test_normal_scheduled_daily_fits_resume_saved_predictions_and_publish_complete_vectors(
        file_backed_store, monkeypatch, record_property, caplog, intervening_metadata):
    store = file_backed_store
    value = _seed_library(store, _seed_catalog(store))
    now, original, expected = value['now'], value['original'], set(value['keys'])
    monkeypatch.setattr(model_setup, 'CONFIGS', [('svd', 2), ('svd', 3)])
    fit = daily.training.build_vectors_from_baskets
    current_store, calls, observations = [store], [], []
    completed, resume = Event(), Event()
    metadata_changes = []

    def observed_fit(baskets, *, dim, method, weights):
        target = current_store[0]
        keys, vectors = fit(baskets, dim=dim, method=method, weights=weights)
        calls.append({'dim': dim, 'method': method, 'keys': list(keys),
            'shape': list(vectors.shape), 'finite': bool(np.isfinite(vectors).all()),
            'query_only': target.conn.execute('PRAGMA query_only').fetchone()[0],
            'thread': get_ident()})
        if intervening_metadata and len(calls) == 3:
            completed.set()
            assert resume.wait(10), 'The completed current-library fit was not released'
        return keys, vectors

    monkeypatch.setattr(daily.training, 'build_vectors_from_baskets', observed_fit)
    readiness = daily.readiness(store, now)
    record_property('initial_readiness', readiness)
    assert readiness['state'] == 'ready'

    def scheduled(target, at):
        current_store[0] = target
        # An existing daily-choice receipt isolates known #2152; model due,
        # historical capture, real fitting and saved run remain uncontrolled.
        target.rec_proposals.put_proposals('choice_daily', {'schema': 1, 'at': at}, at)
        if intervening_metadata and len(calls) == 2:
            # This harness thread only drives the existing ticker helper; the
            # actual calculation still runs on the real WorkerCoordinator.
            with ThreadPoolExecutor(max_workers=1) as harness:
                future = harness.submit(scheduled_choices, target, monkeypatch, at)
                try:
                    assert completed.wait(10), 'The final scheduled real fit did not complete'
                    other = Store.open_current(target._db_path)
                    try:
                        source = other.tracks.track_ids_for_videos(['40'])['40']
                        revision = other.rec_refresh.revision()
                        other.tracks.set_track_year(source, 2001)
                        metadata_changes.append({'source_id': source, 'selected_year': 2001,
                            'before_revision': revision, 'after_revision': other.rec_refresh.revision()})
                    finally:
                        other.conn.close()
                finally:
                    resume.set()
                phases = future.result(timeout=30)
        else:
            phases = scheduled_choices(target, monkeypatch, at)
        run = target.model_selection.latest_daily_selection()
        rows = target.rec_model.get_rec_vectors()
        observations.append({'at': at, 'phases': phases, 'run': run,
            'serving_unchanged': rows == original,
            'served_keys': [key for key, _blob in rows],
            'next_daily_at': target.model_selection.next_daily_at()})
        record_property('scheduled_observations', observations)
        record_property('actual_fit_calls', calls)
        record_property('metadata_changes', metadata_changes)
        failures = [(row.getMessage(), type(row.exc_info[1]).__name__, str(row.exc_info[1]))
                    for row in caplog.records if row.exc_info and row.levelno >= logging.WARNING]
        record_property('worker_exceptions', failures)
        assert not phases['failures'] and not failures, (phases['failures'], failures)
        assert run is not None
        assert phases['turns'] and all(row[1:3] == (1, True) for row in phases['turns'])
        assert phases['publications'] and all(row[1:3] == (0, True) for row in phases['publications'])
        return run, rows

    first, rows = scheduled(store, now)
    record_property('entry_point', 'RecWorker.start_ticker -> real recommendation grooming -> real choices_due -> PendingDispatch CHOICES -> ServingTasks.choices -> daily model historical fits and current fit/publication -> ordinary model readers')
    assert first['status'] == 'running' and rows == original
    assert len(first['_evaluations']) == 1 and first['_evaluations'][0]['valid']
    assert calls and calls[0]['dim'] == 2 and set(calls[0]['keys']) == expected
    path = store._db_path
    store.conn.close()
    reopened = Store.open_current(path)
    try:
        retained = reopened.model_selection.latest_daily_selection()
        record_property('first_reopened_run', retained)
        assert retained == first
        assert reopened.rec_model.get_rec_vectors() == original
        second, rows = scheduled(reopened, reopened.model_selection.next_daily_at())
        assert second['id'] == first['id'] and second['status'] == 'running'
        assert rows == original
        assert second['_evaluations'][0] == first['_evaluations'][0]
        assert len(second['_evaluations']) == 2 and second['_evaluations'][1]['valid']
        final, rows = scheduled(reopened, reopened.model_selection.next_daily_at())
        record_property('final_run', final)
        record_property('final_setup', model_setup.current_setup(reopened))
        record_property('actual_fit_calls', calls)
        assert final['id'] == first['id'] and final['status'] in ('applied', 'retained')
        assert final['phase'] == 'complete' and final['published_vectors']
        assert model_setup.current_setup(reopened) == final['selected']
        assert set(key for key, _blob in rows) == expected
        assert all(np.frombuffer(blob, dtype=np.float32).shape == (final['selected']['dim'],)
                   and np.isfinite(np.frombuffer(blob, dtype=np.float32)).all() for _key, blob in rows)
        assert [call['dim'] for call in calls] == [2, 3, final['selected']['dim']]
        assert all(call['query_only'] == 1 and call['finite'] for call in calls)
    finally:
        reopened.conn.close()
    restored = Store.open_current(path)
    try:
        record_property('completed_reopened_run', restored.model_selection.latest_daily_selection())
        assert restored.model_selection.latest_daily_selection() == final
        assert restored.rec_model.get_rec_vectors() == rows
        assert model_setup.current_setup(restored) == final['selected']
    finally:
        restored.conn.close()


@pytest.mark.parametrize('action', ['pause', 'restore'])
def test_http_owner_request_during_actual_final_fit_survives_worker_completion_and_reopen(
        file_backed_store, monkeypatch, record_property, caplog, action):
    store = file_backed_store
    value = _seed_library(store, _seed_catalog(store))
    now, original = value['now'], value['original']
    monkeypatch.setattr(model_setup, 'CONFIGS', [('svd', 2), ('svd', 3)])
    previous = [(key, np.full(4, index + 1, dtype=np.float32).tobytes())
                for index, key in enumerate(value['keys'])]
    restore_id = None
    if action == 'restore':
        store.rec_model.replace_rec_vectors(previous)
        prior = {'kind': 'daily', 'ran_at': now - 2 * daily.DAY,
            'evidence_end': -100 * daily.DAY, 'status': 'applied',
            'previous': {'method': 'svd', 'dim': 4}, 'selected': {'method': 'svd', 'dim': 2},
            'grid': [], 'reason': 'Controlled predecessor for exact restoration'}
        restore_id = store.model_selection.start_selection(prior['ran_at'], prior)
        store.model_selection.save_selection(restore_id, prior, rows=original)
    assert store.rec_model.get_rec_vectors() == original
    fit, calls = daily.training.build_vectors_from_baskets, []
    completed, request_queued = Event(), Event()

    def observed_fit(*args, **kwargs):
        keys, vectors = fit(*args, **kwargs)
        calls.append({'dim': kwargs['dim'], 'keys': list(keys),
            'finite': bool(np.isfinite(vectors).all()),
            'query_only': store.conn.execute('PRAGMA query_only').fetchone()[0]})
        if len(calls) == 3:
            completed.set()
            assert request_queued.wait(10), 'The actual HTTP owner request was not queued'
        return keys, vectors

    monkeypatch.setattr(daily.training, 'build_vectors_from_baskets', observed_fit)
    preparation = []
    for at in (now, now + 5):
        store.rec_proposals.put_proposals('choice_daily', {'schema': 1, 'at': at}, at)
        phases = scheduled_choices(store, monkeypatch, at)
        run = store.model_selection.latest_daily_selection()
        preparation.append({'at': at, 'phases': phases, 'run': run})
        assert not phases['failures']
        assert store.rec_model.get_rec_vectors() == original
        assert run['status'] == 'running'
    record_property('saved_historical_comparisons', preparation)
    assert len(run['_evaluations']) == 2
    app = create_app(store, dict, now_fn=lambda: now + 10, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        assert app.state.ctx.work.wait(5)
        coordinator = app.state.ctx.work.coordinator
        submit = coordinator.submit
        queued = []

        def observed_submit(target, **kwargs):
            future = submit(target, **kwargs)
            if kwargs.get('priority') == 0:
                queued.append({'name': kwargs.get('name'), 'fit_finished': completed.is_set()})
                request_queued.set()
            return future

        monkeypatch.setattr(coordinator, 'submit', observed_submit)
        store.rec_proposals.put_proposals('choice_daily', {'schema': 1, 'at': now + 10}, now + 10)
        with ThreadPoolExecutor(max_workers=1) as harness:
            future = harness.submit(scheduled_choices, store, monkeypatch, now + 10,
                                    worker=app.state.ctx.rec_worker)
            try:
                assert completed.wait(10), 'The actual final daily fit did not complete'
                response = client.post('/taste/model-selection/' + action)
                record_property('owner_http_status', response.status_code)
                record_property('owner_http_body', response.text)
                record_property('queued_owner_requests', queued)
                record_property('owner_request_after_response', {
                    'paused': store.settings.get_setting('rec_selection_paused'),
                    'restore_pending': store.model_selection.restore_pending(),
                    'serving_unchanged': store.rec_model.get_rec_vectors() == original})
                assert response.status_code == 200, response.text
                assert store.settings.get_setting('rec_selection_paused') == '1'
                assert store.model_selection.restore_pending() == (action == 'restore')
                acknowledged_vectors = store.rec_model.get_rec_vectors()
            finally:
                request_queued.set()
            final_phases = future.result(timeout=30)
        final = store.model_selection.latest_daily_selection()
        record_property('actual_fit_calls', calls)
        record_property('final_choice_phases', final_phases)
        record_property('final_daily_run', final)
        assert not final_phases['failures']
        assert final_phases['turns'] and all(row[1:3] == (1, True) for row in final_phases['turns'])
        assert final_phases['publications'] and all(row[1:3] == (0, True) for row in final_phases['publications'])
        assert len(calls) == 3 and all(row['query_only'] == 1 and row['finite'] for row in calls)
        assert store.rec_model.get_rec_vectors() == acknowledged_vectors
        assert not daily.due(store, now + 2 * daily.DAY)
    path = store._db_path
    store.conn.close()
    reopened = Store.open_current(path)
    try:
        assert reopened.rec_model.get_rec_vectors() == acknowledged_vectors
        assert reopened.settings.get_setting('rec_selection_paused') == '1'
        assert reopened.model_selection.latest_daily_selection() == final
        assert reopened.model_selection.restore_pending() == (action == 'restore')
        record_property('reopened_before_restore', {'daily_run': final,
            'paused': reopened.settings.get_setting('rec_selection_paused'),
            'restore_pending': reopened.model_selection.restore_pending(),
            'acknowledged_vectors_retained': reopened.rec_model.get_rec_vectors() == acknowledged_vectors})
        if action == 'restore':
            phases = scheduled_models(reopened, monkeypatch, 'full', now + 20)
            record_property('scheduled_restore_phases', phases)
            record_property('restored_run', reopened.model_selection.selection_run(restore_id))
            assert not phases['errors']
            assert reopened.rec_model.get_rec_vectors() == previous
            assert model_setup.current_setup(reopened) == {'method': 'svd', 'dim': 4}
            assert not reopened.model_selection.restore_pending()
            assert reopened.model_selection.selection_run(restore_id)['status'] == 'restored'
            assert reopened.settings.get_setting('rec_selection_paused') == '1'
    finally:
        reopened.conn.close()
    retained = Store.open_current(path)
    try:
        record_property('final_reopened_state', {
            'setup': model_setup.current_setup(retained),
            'paused': retained.settings.get_setting('rec_selection_paused'),
            'restore_pending': retained.model_selection.restore_pending(),
            'expected_vectors_retained': retained.rec_model.get_rec_vectors() == (previous if action == 'restore' else acknowledged_vectors)})
        assert retained.rec_model.get_rec_vectors() == (previous if action == 'restore' else acknowledged_vectors)
        assert retained.settings.get_setting('rec_selection_paused') == '1'
        failures = [(row.getMessage(), type(row.exc_info[1]).__name__, str(row.exc_info[1]))
                    for row in caplog.records if row.exc_info and row.levelno >= logging.WARNING]
        record_property('worker_exceptions', failures)
        record_property('entry_point', 'Normal scheduled choices and actual final SVD fit -> POST /taste/model-selection/' + action + ' before publication -> completed worker and app lifecycle -> Store.open_current -> ordinary full-model restore turn when requested -> reopen exact serving outcome')
        assert not failures
    finally:
        retained.conn.close()


def test_scheduled_budget_retry_reuses_saved_fit_and_completes_after_reopen(
        file_backed_store, monkeypatch, record_property, caplog):
    store = file_backed_store
    value = _seed_library(store, _seed_catalog(store))
    now, original, expected = value['now'], value['original'], set(value['keys'])
    monkeypatch.setattr(model_setup, 'CONFIGS', [('svd', 2), ('svd', 3)])
    fit, attempts, observations = daily.training.build_vectors_from_baskets, [], []
    current_store = [store]

    def controlled_budget(*args, **kwargs):
        target = current_store[0]
        observed = {'dim': kwargs['dim'], 'query_only': target.conn.execute('PRAGMA query_only').fetchone()[0],
                    'interrupted': len(attempts) == 1}
        attempts.append(observed)
        if observed['interrupted']:
            raise WorkBudgetExceeded('Controlled unfinished second historical fit')
        keys, vectors = fit(*args, **kwargs)
        observed.update(keys=list(keys), finite=bool(np.isfinite(vectors).all()))
        return keys, vectors

    monkeypatch.setattr(daily.training, 'build_vectors_from_baskets', controlled_budget)

    def scheduled(target, at):
        current_store[0] = target
        target.rec_proposals.put_proposals('choice_daily', {'schema': 1, 'at': at}, at)
        phases = scheduled_choices(target, monkeypatch, at)
        run = target.model_selection.latest_daily_selection()
        observations.append({'at': at, 'run': run, 'phases': phases,
                             'next_daily_at': target.model_selection.next_daily_at()})
        record_property('scheduled_retry_observations', observations)
        record_property('actual_fit_attempts', attempts)
        assert not phases['failures']
        assert phases['turns'] and all(row[1:3] == (1, True) for row in phases['turns'])
        assert phases['publications'] and all(row[1:3] == (0, True) for row in phases['publications'])
        return run

    first = scheduled(store, now)
    assert first['status'] == 'running' and len(first['_evaluations']) == 1
    interrupted = scheduled(store, now + 5)
    assert interrupted['id'] == first['id'] and interrupted['status'] == 'running'
    assert interrupted['_evaluations'] == first['_evaluations']
    assert interrupted['budget_retries'] == 1
    assert store.rec_model.get_rec_vectors() == original
    assert not daily.due(store, now + 5)
    path = store._db_path
    store.conn.close()
    reopened = Store.open_current(path)
    try:
        record_property('reopened_interrupted_run', reopened.model_selection.latest_daily_selection())
        assert reopened.model_selection.latest_daily_selection() == interrupted
        assert reopened.rec_model.get_rec_vectors() == original
        retry_at = reopened.model_selection.next_daily_at()
        second = scheduled(reopened, retry_at)
        assert second['id'] == first['id'] and second['status'] == 'running'
        assert len(second['_evaluations']) == 2
        assert second['_evaluations'][0] == first['_evaluations'][0]
        final = scheduled(reopened, reopened.model_selection.next_daily_at())
        rows = reopened.rec_model.get_rec_vectors()
        assert final['id'] == first['id'] and final['status'] in ('applied', 'retained')
        assert final['published_vectors'] and final['phase'] == 'complete'
        assert set(key for key, _blob in rows) == expected
        assert all(np.isfinite(np.frombuffer(blob, dtype=np.float32)).all() for _key, blob in rows)
        assert [row['dim'] for row in attempts] == [2, 3, 3, final['selected']['dim']]
        assert all(row['query_only'] == 1 for row in attempts)
        assert all(row['interrupted'] or row['finite'] for row in attempts)
    finally:
        reopened.conn.close()
    retained = Store.open_current(path)
    try:
        record_property('completed_reopened_retry_run', retained.model_selection.latest_daily_selection())
        record_property('completed_vectors_retained', retained.rec_model.get_rec_vectors() == rows)
        failures = [(row.getMessage(), type(row.exc_info[1]).__name__, str(row.exc_info[1]))
                    for row in caplog.records if row.exc_info and row.levelno >= logging.WARNING]
        record_property('worker_exceptions', failures)
        record_property('entry_point', 'Normal scheduled choices -> real first historical fit -> controlled unfinished second-fit budget failure -> saved retry -> Store.open_current -> normal real second and final fits -> ordinary serving readers -> reopen')
        assert retained.model_selection.latest_daily_selection() == final
        assert retained.rec_model.get_rec_vectors() == rows
        assert model_setup.current_setup(retained) == final['selected']
        assert not failures
    finally:
        retained.conn.close()
