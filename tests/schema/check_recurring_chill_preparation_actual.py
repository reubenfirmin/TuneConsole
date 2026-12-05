"""Observe actual-library Vibe publication through normal recurring startup."""

import json
import logging
import threading
from time import monotonic

from fastapi.testclient import TestClient
import pytest

from tests.audio_model_support import enable_models
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.controllers.vibe_predictions import VibePredictions
from yt_playlist.core.store import Store
from yt_playlist.rec.progressive import Preparation
from yt_playlist.web.app import create_app


def _pending(store):
    return [dict(row) for row in store.conn.execute('''
        SELECT group_key,revision,cursor FROM rec_vibe_pending
        WHERE position>0 ORDER BY position
    ''')]


def test_normal_startup_worker_saves_useful_vibe_results(monkeypatch, caplog):
    report = {'entry_point': 'create_app(background_work=True) lifespan; GET /',
              'limits': 'Private actual library; ordinary pytest disables periodic '
                        'external sync; no paired extension or provider clients.'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    enable_models(monkeypatch)
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    caplog.set_level(logging.INFO, logger='yt_playlist')
    store = Store(path)
    local = threading.local()
    completed = threading.Event()
    captures = []
    production_capture = Preparation.capture
    production_plan = VibePredictions.prepare_publication

    def observe_plan(controller, tracks, resolved, touched, now):
        plan = production_plan(controller, tracks, resolved, touched, now)
        if getattr(local, 'plans', None) is not None and plan.publications:
            local.plans.append({
                'keys': list(tracks),
                'publications': [list(row[:7]) for row in plan.publications],
            })
        return plan

    def observe_capture(preparation, now):
        local.plans = []
        started = monotonic()
        try:
            published = production_capture(preparation, now)
            observation = {'elapsed_seconds': monotonic() - started,
                           'returned': published, 'plans': local.plans,
                           'pending': _pending(store)}
            captures.append(observation)
            if not published or not local.plans:
                return published
            saved = []
            for plan in local.plans:
                for recording, vibe, score, support, source, measurement, prediction in plan['publications']:
                    row = store.conn.execute('''
                        SELECT score,support,source,measurement_id,prediction_id
                        FROM vibe_recording_fits WHERE recording_id=? AND vibe=?
                    ''', (recording, vibe)).fetchone()
                    expected = (score, support, source, measurement, prediction)
                    actual = tuple(row) if row else None
                    saved.append({'recording': recording, 'vibe': vibe,
                                  'expected': expected, 'saved': actual,
                                  'matches': actual == expected})
            observation['saved_fits'] = saved
            if saved and all(row['matches'] for row in saved):
                completed.set()
            return published
        finally:
            local.plans = None

    monkeypatch.setattr(VibePredictions, 'prepare_publication', observe_plan)
    monkeypatch.setattr(Preparation, 'capture', observe_capture)
    app = None
    try:
        store.init_schema()
        report['pending_before'] = _pending(store)
        assert report['pending_before'], 'This baseline must have unfinished real work'
        report['content_before'] = store.prepared_content.progress()
        app = create_app(store, dict, background_work=True)
        started = monotonic()
        with TestClient(app, base_url='http://localhost') as client:
            response = client.get('/')
            report['home_status'] = response.status_code
            assert response.status_code == 200
            while not completed.wait(1):
                report['observation_seconds'] = monotonic() - started
                report['ticker_started'] = app.state.ctx.rec_worker._ticker_started
                report['active_work'] = app.state.ctx.work.active
                report['captures'] = captures
                report_file('recurring-chill-preparation.json').write_text(
                    json.dumps(report, indent=2, default=str) + '\n')
                assert monotonic() - started < 180, (
                    'Review observation budget ended before a useful recurring publication; '
                    'inspect saved progress, not an owner-defined speed failure')
        report['observation_seconds'] = monotonic() - started
        report['pending_after'] = _pending(store)
        report['content_after'] = store.prepared_content.progress()
        report['captures'] = captures
        assert completed.is_set()
        # Check the ordinary persisted result again after normal worker shutdown.
        observed = next(capture for capture in captures if capture.get('saved_fits'))
        report['retained_fits'] = []
        for fit in observed['saved_fits']:
            row = store.conn.execute('''
                SELECT score,support,source,measurement_id,prediction_id
                FROM vibe_recording_fits WHERE recording_id=? AND vibe=?
            ''', (fit['recording'], fit['vibe'])).fetchone()
            report['retained_fits'].append({'recording': fit['recording'], 'vibe': fit['vibe'],
                                          'saved': list(row) if row else None})
            assert tuple(row) == tuple(fit['expected'])
    finally:
        report['captures'] = captures
        report['logs'] = [{'level': record.levelname, 'logger': record.name,
                           'message': record.getMessage()}
                          for record in caplog.records
                          if 'content' in record.getMessage().lower()
                          or 'basis' in record.getMessage().lower()
                          or record.levelno >= logging.WARNING]
        report_file('recurring-chill-preparation.json').write_text(
            json.dumps(report, indent=2, default=str) + '\n')
        store.conn.close()
