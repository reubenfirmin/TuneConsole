"""Check the dialog's direct access endpoint with saved actual-library usage."""
import json
from time import perf_counter

import pytest
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import account_growth, home_cards
from yt_playlist.web.app import create_app


def test_saved_vibes_access_without_home_assembly(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    # The managed runtime imports the worktree without installing its package metadata.
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    store = Store(path)
    try:
        store.init_schema()
        usage = store.rec_proposals.choice_usage()
        report['vibe_episodes'] = usage.get('vibe_episodes', 0)
        assert report['vibe_episodes'] > 0, 'This check needs actual earned Vibes usage'
        started = perf_counter()
        assert account_growth.retained_access(store, 'vibes')
        report['lookup_ms'] = (perf_counter() - started) * 1000
        app = create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False)

        def unexpected(*args, **kwargs):
            pytest.fail('The dialog access endpoint loaded Home growth, mixes or On Air')

        monkeypatch.setattr(account_growth, 'view', unexpected)
        monkeypatch.setattr(home_cards.HomeCards, 'cards', unexpected)
        monkeypatch.setattr(app.state.ctx.radio, 'bootstrap', unexpected)
        with TestClient(app, base_url='http://127.0.0.1') as client:
            started = perf_counter()
            response = client.get('/home/vibes-access')
            report['endpoint_ms'] = (perf_counter() - started) * 1000
            report['status'] = response.status_code
            report['response'] = response.json()
        assert response.status_code == 200
        assert response.json() == {'allowed': True}
    finally:
        store.conn.close()
        report_file('vibes-access-actual.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
