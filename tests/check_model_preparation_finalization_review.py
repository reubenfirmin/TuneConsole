"""Independently inspect full and incremental fits on normal scheduled turns."""
import logging
from threading import Event, get_ident
from types import SimpleNamespace

import pytest
import numpy as np
from fastapi.testclient import TestClient

from tests.model_refresh_support import seed
from tests.store_fixture_support import bounded_consumer_schema, native_sql_calls, without_query_timing
from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.core.store import Store
from yt_playlist.library import model_composition
from yt_playlist.rec import progressive
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.rec.worker_queue import Job
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')


@pytest.fixture(scope='module')
def _pristine_current_schema():
    with bounded_consumer_schema((('techno', 'Techno'), ('jazz', 'Jazz'), ('rock', 'Rock'))) as schema:
        yield schema


def scheduled_models(store, monkeypatch, kind, now, *, intervene=None, worker=None):
    owns_worker = worker is None
    if owns_worker:
        worker = RecWorker(SimpleNamespace(store=store, client_provider=dict,
            now_fn=lambda: now, logger=logging.getLogger(__name__)))
    work, finished = worker.work, Event()
    periodic, advance, finalize = worker._periodic, worker._advance, work.coordinator.finalize
    capture, encode = model_composition.capture, progressive.encode_basis
    calculate = model_composition.model_refresh.calculate
    stage, completed = worker._stage, worker.preparation.completed_full
    turns, publications, calculations, completions, errors = [], [], [], [], []
    calculated, resume = Event(), Event()
    completed_models = []

    def phase(name):
        return (name, store.conn.execute('PRAGMA query_only').fetchone()[0],
                work.coordinator.current, get_ident())

    def selected_periodic(name, callback, interval, delay):
        if name == 'recommendation grooming':
            def groom():
                turns.append(phase('normal scheduled grooming'))
                try:
                    return callback()
                except Exception as error:
                    errors.append((type(error).__name__, str(error)))
                    finished.set()
                    raise
                finally:
                    work.coordinator.cancel('rec: ' + name)
            periodic(name, groom, interval, delay)

    def observed_advance():
        turns.append(phase('normal pending dispatch'))
        result = advance()
        if result is None:
            finished.set()
        return result

    def observed_finalize(callback, *args, **kwargs):
        def publish(*values, **options):
            publications.append(phase(getattr(callback, '__qualname__', type(callback).__name__)))
            return callback(*values, **options)
        return finalize(publish, *args, **kwargs)

    def observed_capture(reader):
        calculations.append(('full model capture', reader._read_only,
            reader.conn is not store._connection, work.coordinator.current, get_ident()))
        return capture(reader)

    def observed_encode(*args, **kwargs):
        calculations.append(phase('incremental basis encode'))
        return encode(*args, **kwargs)

    def observed_calculate(*args, **kwargs):
        result = calculate(*args, **kwargs)
        completed_models.append({'generation': result['recording'].generation,
            'keys': sorted(key for key, _blob in result['vectors']['rec_content_vectors']),
            'phase': phase('completed full model calculation')})
        calculated.set()
        assert resume.wait(10), 'The controlled completed-calculation boundary was not released'
        return result

    def observed_stage(name, target, *args, **kwargs):
        turns.append(phase('stage: ' + name))
        return stage(name, target, *args, **kwargs)

    def observed_complete(checkpoint):
        completions.append((phase('full completion checkpoint'), checkpoint))
        return completed(checkpoint)

    with monkeypatch.context() as patch:
        patch.setattr(worker, 'enabled', True)
        for name in ('groups_due', 'bundles_due', 'choices_due', 'tv_due'):
            patch.setattr(MaintenanceCommands, name, lambda *_args, **_kwargs: False)
        if kind == 'full':
            patch.setattr(worker.preparation, 'due', lambda *_args: False)
        else:
            patch.setattr(MaintenanceCommands, 'full_due', lambda *_args, **_kwargs: False)
        patch.setattr(worker.tasks, 'stories_due', lambda: False)
        patch.setattr(worker.tasks, 'taste', lambda: False)
        patch.setattr(worker.tasks, 'home', lambda: False)
        patch.setattr(worker, '_poll_tv', lambda: False)
        patch.setattr(worker, '_refresh_bundles', lambda: False)
        patch.setattr(worker, '_periodic', selected_periodic)
        patch.setattr(worker, '_advance', observed_advance)
        patch.setattr(worker, '_stage', observed_stage)
        patch.setattr(work.coordinator, 'finalize', observed_finalize)
        patch.setattr(model_composition, 'capture', observed_capture)
        patch.setattr(progressive, 'encode_basis', observed_encode)
        patch.setattr(worker.preparation, 'completed_full', observed_complete)
        if intervene is not None:
            patch.setattr(model_composition.model_refresh, 'calculate', observed_calculate)
        try:
            worker.start_ticker()
            if intervene is not None:
                try:
                    assert calculated.wait(10), 'The normal scheduled fitter did not finish its calculation'
                    intervene()
                finally:
                    resume.set()
            assert finished.wait(30), 'Normal scheduled model preparation did not finish'
            assert work.wait(5)
            retry = worker.jobs.retry[Job.FULL if kind == 'full' else Job.PREPARE]
            return {'turns': turns, 'publications': publications, 'calculations': calculations,
                    'completions': completions, 'errors': errors,
                    'completed_models': completed_models,
                    'retry': {'dirty': retry.dirty, 'failures': retry.failures},
                    'preparation': worker.preparation.status()}
        finally:
            resume.set()
            if owns_worker:
                worker.shutdown()
                worker.join(5)
                work.close_admission()
                work.coordinator.shutdown()
                assert work.coordinator.join(5)


@pytest.mark.parametrize('kind', ['full', 'incremental'])
def test_scheduled_model_preparation_retains_output_and_completion_after_reopen(
        file_backed_store, monkeypatch, record_property, caplog, kind):
    store = file_backed_store
    seed(store, track_count=96 if kind == 'full' else 12)
    expected = store.rec_query.library_keys()
    before = store.rec_model.content_generation()
    phases = scheduled_models(store, monkeypatch, kind, 2000.)
    generation = store.rec_model.content_generation()
    keys = set(dict(generation['library']))
    failures = [(row.getMessage(), type(row.exc_info[1]).__name__, str(row.exc_info[1]))
                for row in caplog.records if row.exc_info and row.levelno >= logging.WARNING]
    record_property('entry_point', 'RecWorker.start_ticker -> real recommendation grooming -> real due predicate -> PendingDispatch -> actual model calculation/publication -> ordinary model reader')
    record_property('controlled_corpus', {'kind': kind, 'library_recordings': sorted(expected)})
    record_property('scheduled_phases', phases)
    record_property('before_generation', before)
    record_property('after_generation', generation)
    record_property('served_content_keys', sorted(keys))
    record_property('worker_exceptions', failures)
    store.conn.close()
    reopened = Store.open_current(store._db_path)
    try:
        retained = reopened.rec_model.content_generation()
        retained_keys = set(dict(retained['library']))
        retained_status = progressive.Preparation(reopened).status()
        record_property('reopened_generation', retained)
        record_property('reopened_preparation', retained_status)
        record_property('reopened_content_keys', sorted(retained_keys))
        assert retained == generation and retained_keys == keys
        assert not phases['errors'], phases['errors']
        assert not failures, failures
        assert keys == expected
        assert generation['coherent'] and generation != before
        assert phases['turns'] and all(row[1:3] == (1, True) for row in phases['turns'])
        assert phases['publications'] and all(row[1:3] == (0, True) for row in phases['publications'])
        assert phases['calculations']
        if kind == 'full':
            assert all(row[1:4] == (True, True, True) for row in phases['calculations'])
            assert phases['completions']
            assert retained_status['full']['at'] == 2000.
        else:
            assert all(row[1:3] == (1, True) for row in phases['calculations'])
            assert retained_status['basis']['at'] == 2000.
    finally:
        reopened.conn.close()


def test_http_model_restore_runs_through_scheduled_reader_and_retains_exact_previous_vectors(
        file_backed_store, monkeypatch, record_property, caplog):
    store = file_backed_store
    seed(store)
    keys = sorted(store.rec_query.library_keys())
    incumbent = [(key, np.full(16, index + 1, dtype=np.float32).tobytes())
                 for index, key in enumerate(keys)]
    selected = [(key, np.full(8, -index - 1, dtype=np.float32).tobytes())
                for index, key in enumerate(keys)]
    store.rec_model.replace_rec_vectors(incumbent)
    result = {'ran_at': 1000., 'status': 'applied',
        'previous': {'method': 'svd', 'dim': 16}, 'selected': {'method': 'svd', 'dim': 8},
        'reason': 'Controlled selection for exact restoration', 'grid': []}
    run_id = store.model_selection.start_selection(1000., result)
    store.model_selection.save_selection(run_id, result, rows=selected)
    assert store.rec_model.get_rec_vectors() == selected
    app = create_app(store, dict, now_fn=lambda: 2000., background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        response = client.post('/taste/model-selection/restore')
        record_property('restore_http_status', response.status_code)
        record_property('restore_http_body', response.text)
        assert response.status_code == 200, response.text
        assert store.model_selection.restore_pending()
        assert app.state.ctx.work.wait(5)
        phases = scheduled_models(store, monkeypatch, 'full', 2000., worker=app.state.ctx.rec_worker)
        retained_vectors = store.rec_model.get_rec_vectors()
        run = store.model_selection.selection_run(run_id)
        settings = {key: store.settings.get_setting(key) for key in (
            'rec_dim', 'rec_embed_method', 'rec_selection_paused', 'rec_selection_active_run',
            'rec_selection_display_run', 'rec_selection_restore')}
        pending = store.model_selection.restore_pending()
        failures = [(row.getMessage(), type(row.exc_info[1]).__name__, str(row.exc_info[1]))
                    for row in caplog.records if row.exc_info and row.levelno >= logging.WARNING]
        record_property('entry_point', 'POST /taste/model-selection/restore -> actual Taste command and queued request -> app RecWorker normal grooming ticker -> ModelCommands restore/full fit -> ordinary model and selection readers')
        record_property('scheduled_restore_phases', phases)
        record_property('restored_run', run)
        record_property('restored_settings', settings)
        record_property('exact_incumbent_vectors_restored', retained_vectors == incumbent)
        record_property('restore_pending', pending)
        record_property('worker_exceptions', failures)
    store.conn.close()
    reopened = Store.open_current(store._db_path)
    try:
        record_property('reopened_run', reopened.model_selection.selection_run(run_id))
        record_property('reopened_preparation', progressive.Preparation(reopened).status())
        assert reopened.rec_model.get_rec_vectors() == retained_vectors == incumbent
        assert reopened.model_selection.selection_run(run_id) == run
        assert run['status'] == 'restored' and run['restored_at'] == 2000.
        assert settings['rec_dim'] == '16' and settings['rec_embed_method'] == 'svd'
        assert settings['rec_selection_paused'] == '1'
        assert settings['rec_selection_display_run'] == str(run_id)
        assert not settings['rec_selection_active_run'] and not settings['rec_selection_restore']
        assert not pending and not reopened.model_selection.restore_pending()
        assert not failures and not phases['errors'], (failures, phases['errors'])
        assert phases['preparation']['full']['at'] == 2000.
        assert phases['turns'] and all(row[1:3] == (1, True) for row in phases['turns'])
        assert phases['publications'] and all(row[1:3] == (0, True) for row in phases['publications'])
        assert any('restore_model_selection' in row[0] for row in phases['publications'])
    finally:
        reopened.conn.close()


def test_scheduled_completed_fit_remains_usable_after_intervening_metadata(
        file_backed_store, monkeypatch, record_property, caplog):
    store = file_backed_store
    source_ids = seed(store)
    expected = store.rec_query.library_keys()
    before = store.rec_model.content_generation()
    metadata_store = Store.open_current(store._db_path)
    metadata_changes = []

    def intervene():
        revision = metadata_store.rec_refresh.revision()
        metadata_store.tracks.set_track_genre(source_ids[40], 'Rock')
        metadata_changes.append({'source_id': source_ids[40], 'previous_revision': revision,
            'new_revision': metadata_store.rec_refresh.revision(),
            'selected_genre': metadata_store.tracks.effective_genre_key(source_ids[40])})

    try:
        phases = scheduled_models(store, monkeypatch, 'full', 2000., intervene=intervene)
    finally:
        metadata_store.conn.close()
    generation = store.rec_model.content_generation()
    pending = store.rec_refresh.has_pending_changes()
    failures = [(row.getMessage(), type(row.exc_info[1]).__name__, str(row.exc_info[1]))
                for row in caplog.records if row.exc_info and row.levelno >= logging.WARNING]
    record_property('entry_point', 'Normal recommendation-grooming ticker and full-fit dispatcher; real completed calculation held before publication; separate private Store metadata controller commits an ordinary genre update')
    record_property('metadata_changes', metadata_changes)
    record_property('scheduled_phases', phases)
    record_property('before_generation', before)
    record_property('after_generation', generation)
    record_property('newer_work_pending', pending)
    record_property('worker_exceptions', failures)
    store.conn.close()
    reopened = Store.open_current(store._db_path)
    try:
        retained = reopened.rec_model.content_generation()
        record_property('reopened_generation', retained)
        record_property('reopened_preparation', progressive.Preparation(reopened).status())
        assert retained == generation
        assert metadata_changes[0]['new_revision'] > metadata_changes[0]['previous_revision']
        assert metadata_changes[0]['selected_genre'] == 'rock'
        assert not phases['errors'] and not failures, (phases['errors'], failures)
        assert len(phases['completed_models']) == 1
        completed = phases['completed_models'][0]
        assert set(completed['keys']) == expected
        assert generation['generation'] == completed['generation'], {
            'completed': completed['generation'], 'served': generation['generation'],
            'retry': phases['retry'], 'checkpoint': phases['preparation']['full']}
        assert set(dict(generation['library'])) == expected
        assert pending and reopened.rec_refresh.has_pending_changes()
    finally:
        reopened.conn.close()
