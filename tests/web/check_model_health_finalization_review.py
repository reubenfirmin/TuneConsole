"""Request real diagnostic work through HTTP and inspect saved/served output."""
from threading import Event, get_ident

from fastapi.testclient import TestClient
import numpy as np
import pytest

from tests.model_refresh_support import seed
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import BACKGROUND
from yt_playlist.rec import model_health
from yt_playlist.web.app import create_app


def requested_report(store, monkeypatch, now):
    app = create_app(store, dict, now_fn=lambda: now, background_work=False)
    worker, work = app.state.ctx.rec_worker, app.state.ctx.work
    worker.enabled = True
    finished = Event()
    advance, finalize, calculate = worker._advance, work.coordinator.finalize, model_health.calculate
    writer = store.conn
    turns, publications, calculations = [], [], []

    def phase(operation):
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                work.coordinator.current, get_ident())

    def observed_advance():
        turns.append(phase('normal requested pending dispatch'))
        result = advance()
        if result is None:
            finished.set()
        return result

    def observed_calculate(reader, *args, **kwargs):
        calculations.append((*phase('actual diagnostic calculation'),
                             reader._read_only, reader.conn is writer))
        return calculate(reader, *args, **kwargs)

    def observed_finalize(callback, *args, **kwargs):
        def publish(*values, **options):
            publications.append(phase(getattr(callback, '__qualname__', type(callback).__name__)))
            return callback(*values, **options)
        return finalize(publish, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(worker, '_advance', observed_advance)
        scoped.setattr(worker, '_poll_tv', lambda: False)
        scoped.setattr(work.coordinator, 'finalize', observed_finalize)
        scoped.setattr(model_health, 'calculate', observed_calculate)
        with TestClient(app, base_url='http://localhost') as http:
            first = http.get('/taste/recall')
            assert first.status_code == 200, first.text
            assert finished.wait(20), 'Normal HTTP diagnostic request did not finish its scheduled work'
            work.coordinator.call(lambda: None, priority=BACKGROUND)
            saved = store.rec_proposals.get_proposals('model_health')
            second = http.get('/taste/recall')
            assert second.status_code == 200, second.text
            return {'saved': saved, 'view': model_health.view(store, now), 'html': second.text,
                    'failures': dict(worker.projections.failures), 'turns': turns,
                    'calculations': calculations, 'publications': publications}


@pytest.mark.parametrize('populated', [False, True])
def test_normal_health_http_request_publishes_and_serves_real_diagnostics_after_reopen(
        file_backed_store, monkeypatch, record_property, populated):
    store = file_backed_store
    if populated:
        seed(store)
        # Controlled reference vectors make the real playlist and projection
        # evaluators exercise eligible inputs, rather than their no-model exit.
        keys = [row[0] for row in store.conn.execute('SELECT identity_key FROM recordings ORDER BY id')]
        store.rec_model.replace_rec_vectors([
            (key, np.array([1. + i / 100, (i % 7) / 7, (i % 11) / 11], dtype=np.float32).tobytes())
            for i, key in enumerate(keys)])
    first = requested_report(store, monkeypatch, 100000.)
    record_property('entry_point', 'GET /taste/recall -> trigger_health_refresh -> actual scheduled PendingDispatch -> real model_health calculation/publication -> normal GET')
    record_property('controlled_reference_vectors', populated)
    record_property('first_report_and_phases', {key: value for key, value in first.items() if key != 'html'})
    assert first['saved'] is not None

    path = store._db_path
    store.conn.close()
    reopened = Store(path)
    try:
        reopened.init_schema()
        second = requested_report(reopened, monkeypatch, 200000.)
        record_property('reopened_report_and_phases', {key: value for key, value in second.items() if key != 'html'})
        for result, at in ((first, 100000.), (second, 200000.)):
            assert result['saved']['built_at'] == at
            assert result['view']['health_ready'] is True
            assert result['view']['health_pending'] is False
            assert result['failures'].get('model_health') == 0
            assert result['turns'] and all(row[1:3] == (1, True) for row in result['turns'])
            assert result['calculations'] and all(row[1:3] == (1, True) and row[4:] == (True, False)
                                                   for row in result['calculations'])
            assert result['publications'] and all(row[1:3] == (0, True) for row in result['publications'])
            assert 'How well it predicts' in result['html']
            if populated:
                assert result['saved']['recall']['trials'] == 8
                assert result['saved']['proj']['trials'] > 0
                assert '8 playlists tested' in result['html']
                assert 'tracks scored' in result['html']
            else:
                assert result['saved']['recall']['trials'] == 0
                assert 'Not enough playlist data' in result['html']
                assert 'Not enough history' in result['html']
                assert 'Not enough track details' in result['html']
    finally:
        reopened.conn.close()
