"""Inspect actual-library group consumers without touching installed playback."""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
from socket import socket
import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import live_group_worker
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_rendered_current_group_consumers(page, monkeypatch):
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip("Requires a private managed actual-library snapshot")
    monkeypatch.setattr(updatecheck, "_raw_version", lambda: "0.1.21.dev0")
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        assert live_group_worker.groom_batch(store, time.time() + 3600)
        # Reset only the private copy's captured session so the seed grid is visible.
        with store.conn.atomic():
            store.conn.execute("UPDATE radio_sessions SET selected=0 WHERE selected=1")
        app = create_app(store, lambda: {}, background_work=False)
        app.state.ctx.radio.stop()
        with socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(
                app, host="127.0.0.1", port=port, log_level="warning"))
            with LiveServer(server, sockets=[sock]):
                for width in (1440, 1024):
                    page.set_viewport_size({"width": width, "height": 1000})
                    page.goto(f"http://127.0.0.1:{port}/taste#groups", timeout=90000)
                    table = page.get_by_role("table", name="Music groups")
                    expect(table).to_be_visible(timeout=90000)
                    rows = table.locator("tbody tr")
                    group_count = rows.count()
                    assert all(size > 0 for size in rows.evaluate_all(
                        "rows => rows.map(row => Number(row.dataset.size))"))
                    expect(page.locator(".taste-group-metrics div").filter(has_text="Groups")).to_contain_text(
                        f"{group_count:,}")
                    expect(page.locator(".taste-library-styles [role=img]")).to_have_count(group_count)
                    expect(table).not_to_contain_text("rock (Wish You Were Here)")
                    expect(table).not_to_contain_text("electronic (Birth)")
                    evidence[str(width)] = {"groups": table.locator("tbody tr").count()}
                    page.screenshot(path=report_file(f"groups-top-{width}.png"))
                    page.evaluate("window.scrollTo({top: document.body.scrollHeight, behavior: 'instant'})")
                    expect(table.locator("tbody tr").last).to_be_in_viewport()
                    page.screenshot(path=report_file(f"groups-tail-{width}.png"))
                    search = page.get_by_role("searchbox", name="Find a group or artist")
                    for term, label in (("Pink Floyd", "pink-floyd"), ("Floating Points", "floating-points")):
                        search.fill(term)
                        expect(table.locator("tbody tr:visible").first).to_contain_text(term)
                        page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
                        evidence[str(width)][label] = table.inner_text()
                        page.screenshot(path=report_file(f"groups-{label}-{width}.png"))
                    search.clear()
                    for panel, selector in (("directions", ".gen-card:has(.gen-play)"),
                                            ("radio", ".radio-seed-start")):
                        page.goto(f"http://127.0.0.1:{port}/?panel={panel}", timeout=90000)
                        expect(page.locator(selector).first).to_be_visible(timeout=90000)
                        page.mouse.move(10, 10)
                        page.evaluate("async () => { await document.fonts.ready; await Promise.all(document.getAnimations().filter(a => a.effect.getTiming().iterations !== Infinity).map(a => a.finished.catch(() => {}))); }")
                        evidence[str(width)][panel] = page.locator(selector).count()
                        page.screenshot(path=report_file(f"{panel}-full-{width}.png"), full_page=True)
                        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                root = Path(__file__).parents[2]
                evidence["source_hashes"] = {
                    name: sha256((root / name).read_bytes()).hexdigest()
                    for name in (
                        "src/yt_playlist/rec/group_names.py",
                        "src/yt_playlist/rec/live_group_worker.py",
                        "src/yt_playlist/web/templates/_partials/taste_grouping_preview.html",
                    )
                }
                Path(report_file("group-review-ui.json")).write_text(json.dumps(evidence, indent=2))
