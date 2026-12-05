"""Inspect the liked-music visualization with a private actual-library snapshot."""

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


def test_actual_library_liked_landscape(page, monkeypatch):
    monkeypatch.setattr(updatecheck, "_raw_version", lambda: "0.1.21.dev0")
    path = managed_database()
    if path is None:
        pytest.skip("Requires a private managed library snapshot")
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        rows = store.listening_analytics.liked_landscape(time())
        total = sum(count for _family, _group, _definition, count in rows)
        placed = sum(count for _family, group, definition, count in rows
                     if group is not None and definition)
        group_count = len({group for _family, group, definition, _count in rows
                           if group is not None and definition})
        app = create_app(store, lambda: {}, background_work=False)
        with socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(
                uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
            )
            with LiveServer(server, sockets=[sock]):
                for width in (1440, 1024):
                    page.set_viewport_size({"width": width, "height": 1000})
                    page.goto(f"http://127.0.0.1:{port}/taste", timeout=90000)
                    page.get_by_role("tab", name="Taste profile").click()
                    visual = page.locator(".taste-liked-map")
                    expect(visual).to_be_visible(timeout=90000)
                    expect(visual.locator(".taste-liked-genre .taste-liked-coverage-label")).to_contain_text(
                        f"of {total} liked songs"
                    )
                    expect(visual.locator(".taste-liked-group .taste-liked-coverage-label")).to_contain_text(
                        f"{placed} of {total} likes"
                    )
                    expect(visual.locator(".taste-liked-pair-chart, .taste-liked-pair-key")).to_have_count(0)
                    expect(visual.get_by_role("heading", name="Music groups", exact=True)).to_be_visible()
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    visual.screenshot(path=report_file(f"liked-landscape-actual-{width}.png"))
                    expect(visual.locator('.taste-liked-heatmap-canvas')).to_have_attribute('data-group-count', str(group_count))
