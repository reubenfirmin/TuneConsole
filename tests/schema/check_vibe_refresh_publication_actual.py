"""Independent real-library publication with a later ordinary listening event."""
from dataclasses import replace
import json
from time import monotonic

import pytest

from tests.audio_model_support import enable_models
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.controllers.vibe_predictions import VibePredictions
from yt_playlist.core.store import Store
from yt_playlist.rec.progressive import Budget, Preparation


@pytest.mark.parametrize('new_listen', [False, True], ids=['quiet-control', 'later-listen'])
def test_completed_vibe_batch_publishes_before_new_listening(monkeypatch, new_listen):
    report = {'new_listen': new_listen,
        'required_result': 'Publish completed useful recording scores; include later evidence on the next pass'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    enable_models(monkeypatch)
    store = Store(path)
    worker = None
    try:
        store.init_schema()
        worker = Preparation(store, budget=replace(Budget(), batch=1))
        prepare = VibePredictions.prepare_publication
        observed = []

        def completed(controller, tracks, resolved, touched, now):
            plan = prepare(controller, tracks, resolved, touched, now)
            if not plan.publications:
                return plan
            keys = list(tracks)
            ids = [tuple(row) for row in store.conn.execute(
                'SELECT id,identity_key FROM recordings WHERE identity_key IN ('
                + ','.join('?' for _ in keys) + ') ORDER BY id', keys)]
            report['completed'] = {'keys': keys, 'recordings': ids,
                'scores': [list(row[:7]) for row in plan.publications],
                'prediction_count': len(plan.predictions)}
            if new_listen:
                source = store.conn.execute('''SELECT r.identity_key,s.video_id FROM recordings r
                    JOIN track_sources s ON s.recording_id=r.id
                    WHERE r.identity_key=? AND s.video_id IS NOT NULL ORDER BY s.id LIMIT 1''',
                    (keys[0],)).fetchone()
                assert source is not None
                account = store.accounts.get_master_account().id
                report['listening_event'] = store.history.record_play_event(
                    account, source[0], source[1], now + 1, source_timezone='UTC',
                    browser_listen_id='independent-vibe-publication-review')
                assert report['listening_event']
            assert ids == [tuple(row) for row in store.conn.execute(
                'SELECT id,identity_key FROM recordings WHERE identity_key IN ('
                + ','.join('?' for _ in keys) + ') ORDER BY id', keys)]
            observed.append(plan)
            return plan

        monkeypatch.setattr(VibePredictions, 'prepare_publication', completed)
        started = monotonic()
        while not observed:
            assert monotonic() - started < 120, 'Review resource bound reached before a recording batch'
            published = worker.capture(report['managed_library']['created_at'])
        report['published'] = published
        report['seconds'] = monotonic() - started
        report['diagnostics'] = {str(key): value for key, value in store.maintenance_diagnostics.reasons.items()}
        report['saved_scores'] = [dict(row) for row in store.conn.execute(
            'SELECT recording_id,vibe,score,source,measurement_id,prediction_id FROM vibe_recording_fits '
            'WHERE recording_id=? ORDER BY vibe', (report['completed']['recordings'][0][0],))]
        assert report['completed']['scores'], 'The real calculation must have useful output'
        assert published, 'Completed scores were discarded when a later listening event arrived'
        for recording, vibe, score, support, source, measurement, prediction in report['completed']['scores']:
            saved = store.conn.execute('SELECT score,support,source,measurement_id,prediction_id '
                'FROM vibe_recording_fits WHERE recording_id=? AND vibe=?', (recording, vibe)).fetchone()
            assert tuple(saved) == (score, support, source, measurement, prediction)
    finally:
        if worker is not None:
            worker.close()
        store.conn.close()
        report_file('vibe-publication-review.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
