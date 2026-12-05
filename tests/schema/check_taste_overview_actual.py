"""Review Taste Overview with a private actual-library snapshot."""

from contextlib import closing
from socket import socket
from time import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_actual_library_taste_overview(page, monkeypatch):
    monkeypatch.setattr(updatecheck, "_raw_version", lambda: "0.1.21.dev0")
    path = managed_database()
    if path is None:
        pytest.skip("Requires a private managed library snapshot")
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time()
        week = store.rec_signals.recent_graduations(limit=None, since=now - 7 * 86400, until=now)
        increases = [record for record in week if record['factor'] > 1][:3]
        decreases = [record for record in week if record['factor'] < 1][:3]
        selected = {record['id'] for record in increases + decreases}
        records = [record for record in week if record['id'] in selected]
        app = create_app(store, lambda: {}, background_work=False)
        with socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(
                uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
            )
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({"width": 1440, "height": 1000})
                response = page.goto(f"http://127.0.0.1:{port}/taste", timeout=90000)
                assert response.ok
                recent = page.locator(".taste-recent-summary")
                expect(recent.get_by_role("heading", name="What’s changed in the last 7 days?")).to_be_visible(timeout=90000)
                expect(recent.locator(".taste-preference-steps > li")).to_have_count(len(records))
                for row, record in zip(recent.locator(".taste-preference-steps > li").all(), records):
                    values = row.locator('.taste-preference-value strong').all_inner_texts()
                    displayed = [float(value.removesuffix('×')) for value in values]
                    assert displayed[-1] == pytest.approx(record['new_weight'], abs=.005)
                    if record['source'] == 'dated-support':
                        assert len(displayed) == 2
                        assert displayed[0] == pytest.approx(record['new_weight'] / record['factor'], abs=.005)
                        if record['factor'] > 1:
                            assert displayed[1] > displayed[0]
                        elif record['factor'] < 1:
                            assert displayed[1] < displayed[0]
                    if record['axis'] in ('genre:idm', 'genre:other:idm'):
                        expect(row.locator('.taste-preference-name')).to_have_text('IDM')
                if increases:
                    expect(recent.locator('.taste-preference-steps > .boost')).to_have_count(len(increases))
                if decreases:
                    expect(recent.locator('.taste-preference-steps > .reduction')).to_have_count(len(decreases))
                for row in recent.locator('.taste-shift-row').all():
                    position = row.locator('.taste-shift-library').evaluate("el => parseFloat(el.style.left)")
                    label = row.locator('.taste-shift-value').first.inner_text()
                    if position > 0:
                        assert label != 'Library 0%', (position, label)
                print('TASTE_OVERVIEW_RECENT=' + recent.inner_text())
                assert recent.locator(".taste-recent-listening").is_visible()
                expect(recent.locator(".taste-recent-feedback, .taste-feedback-note")).to_have_count(0)
                for width in (1440, 1024):
                    page.set_viewport_size({"width": width, "height": 1000})
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    page.screenshot(path=report_file(f"taste-overview-actual-{width}.png"), full_page=True)
                    recent.screenshot(path=report_file(f"taste-overview-recent-{width}.png"))
                recent.get_by_role("link", name="See learning activity").click()
                expect(page.get_by_role("tab", name="Recent & learning")).to_have_attribute("aria-selected", "true")
