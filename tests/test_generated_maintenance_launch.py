"""Mix playback must reach the paused-safe generator through the HTTP guard."""
import json

from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient, _track
from tests.home_fixture_support import home_page_bytecode, home_pages_only, without_metadata_providers
from tests.store_fixture_support import bounded_consumer_schema, file_consumer_store as store
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.usefixtures('home_pages_only', 'without_metadata_providers')


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema):
    return _pristine_empty_schema


def test_maintenance_input_keeps_empty_playlists_and_real_guards(_pristine_current_schema):
    assert _pristine_current_schema.execute('PRAGMA query_only').fetchone()[0] == 1
    assert _pristine_current_schema._revision_script
    assert not _pristine_current_schema.execute('SELECT 1 FROM playlists').fetchone()
    assert not _pristine_current_schema.execute('PRAGMA foreign_key_check').fetchone()


@pytest.fixture(autouse=True)
def maintenance_routes(monkeypatch, home_pages_only):
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, home_generation, sync

    # Keep generation and sync real across the maintenance boundary.
    # The rest of Home's board and tuning endpoints are independent consumers.
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [module.build(ctx)
        for module in (app_update, audio_vibes, home_generation, sync)])


@pytest.mark.parametrize('htmx', [False, True])
def test_mix_launch_waits_for_writable_local_owner(store, htmx):
    account = store.accounts.upsert_account('Main', None, True)
    provider = FakeClient(catalog={'song': _track('song', 'Song', 'Artist', 180)})
    app = create_app(store, lambda: {account: provider}, background_work=False)
    data = {
        'name': 'Maintenance mix', 'launch_id': 'maintenance-check',
        'recipe': json.dumps({'lane': 'wheelhouse', 'mode_id': 1}),
        'tracks': json.dumps([{'video_id': 'song', 'title': 'Song', 'artist': 'Artist'}]),
    }
    headers = {'HX-Request': 'true'} if htmx else {}
    store.activity_paused = True
    before = store.conn.total_changes
    store.conn.execute('PRAGMA query_only=ON')
    try:
        with TestClient(app, base_url='http://127.0.0.1') as client:
            assert client.get('/storage-maintenance/status').json()['active']
            assert client.post('/sync').status_code == 503
            response = client.post('/home/generate', headers=headers, data=data)
            assert response.status_code == 200, response.text
            assert response.text == ''
            assert response.headers['HX-Reswap'] == 'none'
        assert not provider.created
        assert store.conn.total_changes == before
        assert store.playlists.get_playlists() == []
    finally:
        store.conn.execute('PRAGMA query_only=OFF')
        store.activity_paused = False
    from tests.test_playlist_mirroring import settle_mirror

    with TestClient(app, base_url='http://127.0.0.1') as client:
        response = client.post('/home/generate', headers=headers, data=data)
        assert response.status_code == 200, response.text
    local, = store.playlists.get_playlists()
    assert [row['video_id'] for row in store.charts.playlist_tracks_detail(local.id)] == ['song']
    assert local.provider_playlist_id is None
    assert provider.created == []
    assert settle_mirror(store.playlists, local.id, {account: provider}) == 'confirmed'
    mirrored = store.playlists.get_playlist(local.id)
    assert mirrored.provider_playlist_id == provider.created[0][0]
    assert len(provider.created) == 1
