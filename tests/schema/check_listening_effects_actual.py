"""Inspect Now / Today against an isolated actual-library snapshot."""
from contextlib import closing
from datetime import datetime
from socket import socket

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_actual_library_listening_effects(page, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    now = datetime.fromisoformat('2026-11-26T13:34:16+00:00').timestamp()
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, lambda: {}, now_fn=lambda: now, background_work=False)
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1',
                port=sock.getsockname()[1], log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                pending, panel_requests = [], []
                page.on('request', lambda req: panel_requests.append(req.url)
                        if '/taste/panels/learning' in req.url else None)
                page.route('**/taste/viz/listening-effects', lambda route: pending.append(route))
                page.set_viewport_size({'width': 1440, 'height': 1100})
                page.goto(f'http://127.0.0.1:{sock.getsockname()[1]}/taste#learning', timeout=90000)
                current = page.get_by_role('article', name='Now', exact=True)
                today = page.get_by_role('article', name='Today', exact=True)
                expect(current.locator('.listening-count')).to_contain_text('6', timeout=30000)
                expect(today.locator('.listening-count')).to_contain_text('10')
                expect(current.locator('.listening-heard li')).to_have_count(3)
                loaded_requests = len(panel_requests)
                details = current.locator('details')
                details.locator('summary').click()
                assert len(pending) == 1
                pending.pop().abort()
                page.get_by_role('button', name='Show recommendation changes', exact=True).click()
                page.wait_for_function('document.querySelector("#listening-comparison").dataset.failed === "false"')
                assert len(pending) == 1
                pending.pop().continue_()
                table = current.get_by_role('table', name='Now song ranking by musical sound')
                expect(table).to_be_visible(timeout=30000)
                expect(details).to_have_attribute('open', '')
                assert len(panel_requests) == loaded_requests
                details.locator('summary').click()
                expect(table.get_by_role('row').filter(has_text='Apocalypse Please')).to_contain_text('#13')
                expect(table.get_by_role('row').filter(has_text='Apocalypse Please')).to_contain_text('#1')
                expect(current).to_contain_text('No change yet.')
                expect(current).not_to_contain_text('eligible tracks')
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1100})
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.locator('#listening-comparison').screenshot(
                        path=str(report_file(f'listening-effects-actual-{width}.png')))
                current.locator('summary').click()
                expect(current.locator('details')).to_contain_text('Alchemie Dub')
                current.screenshot(path=str(report_file('listening-effects-actual-details.png')))
