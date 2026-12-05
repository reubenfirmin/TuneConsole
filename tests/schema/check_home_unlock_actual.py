"""Render the mature Home journey from a private actual-library snapshot."""
import socket
import time
from contextlib import closing

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import account_growth
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_actual_mature_home_has_no_unlock_star(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        state = account_growth.view(store, time.time())
        assert all(node['unlocked'] for node in state['nodes'] if not node['optional'])
        assert state['unlock_retired'] is True

        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                response = page.goto(f'http://127.0.0.1:{port}/?panel=directions#directions', timeout=90000)
                assert response.ok
                expect(page.get_by_role('tab', name='Your unlocks')).to_be_hidden(timeout=90000)
                expect(page.locator('.growth-unlock-notice .growth-star')).to_be_hidden()
                assert page.evaluate("""() => {
                  const growth = Alpine.$data(document.querySelector('.home-growth'));
                  return growth.notice == null || growth.notice.optional === true;
                }""")
                for label in ('Mix tapes', 'On air', 'Long play', 'TV', 'Discover', 'Into recently'):
                    expect(page.get_by_role('tab', name=label)).to_be_visible()
                page.screenshot(path=report_file('home-unlocks-actual.png'), full_page=True)
