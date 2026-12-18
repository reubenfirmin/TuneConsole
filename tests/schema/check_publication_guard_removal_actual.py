"""Exercise publication readers on a private library."""
import json
import time

import pytest
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition import updatecheck
from yt_playlist.composition.store import Store
from yt_playlist.core.onboarding_progress import MAIN_PATH
from yt_playlist.web.app import create_app


def test_actual_home_mix_tape_and_on_air_reads(monkeypatch, caplog):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    try:
        store.init_schema()
        # Earn access only in this disposable snapshot, as in the navigation check.
        store.onboarding_progress.record(time.time(), usable=MAIN_PATH, setup_complete=True)
        app = create_app(store, lambda: {}, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            report['routes'] = {}
            for route in ('/', '/?panel=directions&fragment=1', '/?panel=radio&fragment=1', '/radio/status'):
                response = client.get(route)
                report['routes'][route] = dict(status=response.status_code, bytes=len(response.content))
                assert response.status_code == 200
                if route == '/?panel=directions&fragment=1':
                    assert len(response.context['protos']) == 4
                if route == '/?panel=radio&fragment=1':
                    assert 'class="radio-home"' in response.text
        failures = [row.getMessage() for row in caplog.records if row.exc_info and row.name.startswith('yt_playlist')]
        report['failures'] = failures
        assert not failures, failures
    finally:
        store.conn.close()
        report_file('publication-surface-reads-actual.json').write_text(json.dumps(report, indent=2)+'\n')
