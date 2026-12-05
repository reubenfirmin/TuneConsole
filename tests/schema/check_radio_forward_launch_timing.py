"""Profile cold On Air forward selection against a managed library copy."""
import json
import time
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('scenario', ['direct', 'grid'])
def test_actual_forward_launch_timing(monkeypatch, scenario):
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed library copy')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            radio = app.state.ctx.radio
            if scenario == 'grid':
                offer = radio.seeds()
                seed = offer['tracks'][0]
                options = {'menu_id': offer['menu_id']}
            else:
                seed = next(row for row in store.radio_catalog.starter_library_tracks(600) if row['video_id'])
                options = {}
            began = time.perf_counter()
            started = radio.start(recording_key=seed['key'], **options)
            evidence['scenario'] = scenario
            evidence['launch_ms'] = (time.perf_counter() - began) * 1000
            assert started['ok']
            evidence['recordings'] = [row['recording_id'] for row in
                                     store.playlists.device_playlist(started['local_id'])['entries']]
            assert len(evidence['recordings']) == 3
            report_file('forward-launch-timing.json').write_text(json.dumps(evidence, indent=2))
            radio.stop()
            assert radio.work.wait(30)
