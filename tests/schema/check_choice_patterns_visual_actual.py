"""Review recorded choice patterns on a private current-library snapshot."""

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
from yt_playlist.rec import choice_evidence
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_actual_library_choice_patterns_render(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip("Requires a private managed library snapshot")
    monkeypatch.setattr(updatecheck, "_raw_version", lambda: "0.1.21.dev0")
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        patterns = choice_evidence.compile_report(store, time())["patterns"]
        assert len(patterns["radio"]["transitions"]) == 6
        assert all(row["count"] == 1 for row in patterns["radio"]["transitions"])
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
                    page.goto(f"http://127.0.0.1:{port}/taste#overview", timeout=90000)
                    summary = page.locator("#taste-overview-panel .taste-choice-summary")
                    expect(summary.get_by_role("heading", name="Mix Tapes picked")).to_be_visible(timeout=90000)
                    expect(summary).to_contain_text(f"{patterns['mixes']['total']} recorded picks")
                    totals = summary.locator('.taste-choice-radio-totals dd')
                    expect(totals.nth(0)).to_have_text(f"{patterns['radio']['tracks']:,}")
                    expect(totals.nth(1)).to_have_text(f"{patterns['radio']['changes']:,}")
                    expect(summary.get_by_role("heading", name="Stream changes by genre")).to_be_visible()
                    examples = summary.get_by_role("list", name="Recent On Air genre transitions")
                    directions = any(row['count'] > 1 for side in ('sources', 'destinations')
                                     for row in patterns['radio'][side])
                    expect(examples.locator("li")).to_have_count(3 if directions else 6)
                    expect(examples.locator(".taste-share-track")).to_have_count(0)
                    expect(examples.locator("li").first).to_contain_text(patterns["radio"]["recent"][0]["source"])
                    expect(examples.locator("li").first).to_contain_text(patterns["radio"]["recent"][0]["destination"])
                    for side, label in [('sources', 'from'), ('destinations', 'to')]:
                        repeated = [row for row in patterns['radio'][side] if row['count'] > 1][:3]
                        if repeated:
                            chart = summary.get_by_role('list', name=f'Genres changed {label}')
                            expect(chart.locator('li')).to_have_count(len(repeated))
                            expect(chart.locator('li').first.locator('strong')).to_have_text(str(repeated[0]['count']))
                    bars = summary.get_by_role('list', name='Most selected Mix Tape genres').locator('.taste-share-track')
                    positions = bars.evaluate_all('nodes => nodes.map(node => node.getBoundingClientRect().x)')
                    assert max(positions) - min(positions) < 1
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    summary.screenshot(path=report_file(f"choice-patterns-actual-{width}.png"))
                print("CHOICE_PATTERNS=" + str(patterns))
