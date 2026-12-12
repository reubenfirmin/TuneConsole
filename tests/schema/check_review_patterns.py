from contextlib import closing
from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.composition import recurring_choice_composition, updatecheck
from yt_playlist.composition.store import Store
from yt_playlist.rec import recurring_choices
from yt_playlist.repos.state_document_files import PATTERNS
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('condition', ['missing-file', 'invalid-bytes', 'absent'])
def test_recovery(condition, monkeypatch):
    state = {}
    path = managed_database(report=state)
    assert path
    now = state['managed_library']['created_at']
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        assert recurring_choices.publication(store)
        current, = PATTERNS.references(store.conn)
        if condition == 'absent':
            with store.conn.atomic():
                PATTERNS.clear(store.conn, 'current')
        elif condition == 'missing-file':
            current.rename(current.with_suffix('.unavailable'))
        else:
            current.write_bytes(b'invalid')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, lambda: {}, background_work=False)
        with TestClient(app, base_url='http://localhost', raise_server_exceptions=False) as client:
            for url in ['/taste','/taste/panels/patterns','/taste/panels/overview']:
                result = client.get(url)
                print(condition, url, result.status_code, 'patterns', 'Listening patterns' in result.text, flush=True)
            recurring_choice_composition.prepare(store, now+86400)
            assert recurring_choices.publication(store)
            assert client.get('/taste/panels/patterns').status_code == 200
            print(condition, 'prepare recovered', flush=True)
