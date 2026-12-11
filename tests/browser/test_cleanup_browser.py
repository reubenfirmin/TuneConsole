"""Resolve an exact duplicate playlist group through Cleanup."""
import socket
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import FakeClient
from tests.live_server import LiveServer
from yt_playlist.web.app import create_app

pytestmark = pytest.mark.browser


@pytest.fixture
def live_cleanup_app(store):
    iid = store.accounts.upsert_account("Main", None, True)
    tracks = [store.tracks.upsert_track(f"d{i}", f"D{i}", "X", None, None, 1) for i in range(4)]
    for ytm, title in (("PLD1", "Dup A"), ("PLD2", "Dup B")):
        pid = store.playlists.upsert_playlist(iid, ytm, title, len(tracks), "h", 1.0)
        store.playlists.set_playlist_tracks(pid, tracks)
    app = create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        with LiveServer(server, sockets=[sock]):
            yield f"http://127.0.0.1:{port}"


def test_keep_one_resolves_duplicate_group(live_cleanup_app, page):
    page.goto(f"{live_cleanup_app}/cleanup")
    expect(page.get_by_role('heading', level=1)).to_have_text('Playlist Organizer')
    expect(page.get_by_role('navigation', name='Playlist Organizer sections')).to_have_count(0)
    expect(page.get_by_text("identical copies")).to_be_visible()
    page.get_by_role("button", name="Keep this one").first.click()
    page.get_by_text("identical copies").wait_for(state="hidden", timeout=4000)


def test_cleanup_shows_active_sections_and_can_restore_dismissed_group(live_cleanup_app, store, page, request):
    account = store.accounts.get_accounts()[0].id
    store.playlists.upsert_playlist(account, "PLEMPTY", "Old queue", 0, "h", 1.0)
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.goto(f"{live_cleanup_app}/cleanup")

    navigation = page.get_by_role("navigation", name="Cleanup sections")
    expect(navigation.get_by_role("link", name="Exact duplicates")).to_have_attribute("href", "#dupes")
    expect(navigation.get_by_role("link", name="Empty playlists")).to_have_attribute("href", "#empty")
    expect(page.get_by_role("heading", name="Overlaps", exact=True)).to_have_count(0)
    all_clear = page.get_by_role("region", name="No cleanup suggestions")
    expect(all_clear).to_have_count(0)
    page.screenshot(path=str(Path(request.config.getoption("output")) / "cleanup-active.png"))

    page.get_by_role("button", name="Ignore this merge").click()
    expect(page.get_by_role("heading", name="Exact duplicates")).to_have_count(0)
    page.get_by_role("region", name="Empty playlists").get_by_role("button", name="Ignore", exact=True).click()
    expect(all_clear).to_be_visible()
    expect(page.get_by_role("heading", name="Dismissed suggestions")).to_be_visible()
    skipped = page.get_by_text("Skipped cleanup suggestions", exact=True)
    expect(page.get_by_text("Dup A + Dup B", exact=False)).to_be_hidden()
    page.screenshot(path=str(Path(request.config.getoption("output")) / "cleanup-all-clear.png"), animations="disabled")

    skipped.focus()
    skipped.press("Enter")
    expect(page.get_by_text("Dup A + Dup B", exact=False)).to_be_visible()
    page.screenshot(path=str(Path(request.config.getoption("output")) / "cleanup-dismissed.png"))
    page.get_by_role("row").filter(has_text="Dup A + Dup B").get_by_role("button", name="Stop ignoring").click()
    expect(page.get_by_role("heading", name="Exact duplicates")).to_be_visible()
    expect(all_clear).to_have_count(0)
