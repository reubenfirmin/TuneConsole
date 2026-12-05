"""Render retained Vibes results without rebuilding the accuracy publication."""
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database
from yt_playlist.core.store import Store
from yt_playlist.rec import vibe_accuracy
from yt_playlist.web.app import create_app


def test_actual_library_saved_vibes_render():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        reports = [vibe_accuracy.history(store.vibe_models.accuracy, key)
                   for key in vibe_accuracy.PRESETS]
        dates = {day['date'] for report in reports for day in report['days']}
        if not dates:
            pytest.skip('The selected snapshot has no retained dated accuracy results')
        app = create_app(store, lambda: {}, background_work=False)
        with TestClient(app, base_url='http://127.0.0.1') as client:
            response = client.get('/taste/panels/vibes')
        assert response.status_code == 200
        assert 'Vibe fit' in response.text
        assert 'Vibe prediction error' in response.text
        for day in dates:
            assert f'data-date="{day}"' in response.text
        print(f'Rendered {len(reports)} saved Vibes reports, {min(dates)} through {max(dates)}')
