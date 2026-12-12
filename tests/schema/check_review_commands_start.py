from contextlib import closing
import pytest
from fastapi.testclient import TestClient
from tests.library_image.fixtures import managed_database
from yt_playlist.composition import updatecheck
from yt_playlist.composition.store import Store
from yt_playlist.repos.state_document_files import COMMANDS
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('damage', [False, True])
def test_registry_start(damage, monkeypatch):
    path = managed_database(report={})
    assert path
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        assert len(COMMANDS.read(store.conn,'definitions')) == 2
        current, = COMMANDS.references(store.conn)
        if damage:
            current.write_bytes(b'invalid')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        with TestClient(create_app(store, lambda: {}, background_work=False), base_url='http://localhost') as client:
            assert client.get('/playlists').status_code == 200
