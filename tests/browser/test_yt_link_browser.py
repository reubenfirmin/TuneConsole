"""Album titles open recording details; Play submits the ordinary recording queue.

Needs a real browser: the behavior under test is playback-controls.js's capture-phase click interceptor, which
TestClient cannot run.
"""
from pathlib import Path
import socket

import pytest
import uvicorn
from playwright.sync_api import expect

from yt_playlist.web.app import create_app
from tests.conftest import FakeClient
from tests.live_server import LiveServer
from tests.browser.quiet_action_support import action_evidence  # noqa: F401

pytestmark = pytest.mark.browser


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def live_album_app(store):
    s = store
    iid = s.accounts.upsert_account("Main", None, True)
    album = {"title": "The Album", "year": "2001", "artists": [{"name": "Artist X"}], "thumbnails": [],
             "tracks": [{"title": "One", "videoId": "v1", "duration": "3:01",
                         "artists": [{"name": "Artist X"}]}]}
    app = create_app(s, lambda: {iid: FakeClient(albums={"MPREb_x": album})}, now_fn=lambda: 1.0)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    with LiveServer(server):
        yield f"http://127.0.0.1:{port}"


def _wire(page, plays):
    """Keep provider traffic controlled and record ordinary recording launches."""
    page.context.route("**://music.youtube.com/**",
                       lambda route: route.fulfill(status=200, content_type="text/html", body="ytm"))
    page.context.route("**/api/music/play", lambda route: (plays.append(route.request.post_data_json),
                                                 route.fulfill(json={"status": "playing"})))


def test_album_song_title_opens_details_without_changing_playback(live_album_app, page, store):
    plays = []
    _wire(page, plays)
    page.goto(f"{live_album_app}/album?browse=MPREb_x")
    expect(page.locator("a.ptitle")).to_have_count(1)
    detail = f'/track/recording/{store.tracks.recording_for_source("v1")}'
    assert page.locator("a.ptitle").get_attribute("href") == detail
    page.locator("a.ptitle").click()
    expect(page.get_by_role("heading", name="One", exact=True)).to_be_visible()
    expect(page).to_have_url(live_album_app + detail)
    assert len(page.context.pages) == 1
    assert plays == []


def test_play_button_uses_the_ordinary_recording_queue(live_album_app, page, store, request, action_evidence):
    plays = []
    _wire(page, plays)
    page.goto(f"{live_album_app}/album?browse=MPREb_x")
    # The shared song dialog has unpopulated artwork until it opens. Its Play
    # control must remain hidden, rather than becoming a malformed album action.
    expect(page.locator('.song-playlist-dialog')).not_to_have_attribute('open', '')
    expect(page.locator('.song-playlist-dialog .pl-play')).to_be_hidden()
    expect(page.locator('.pl-play:visible')).to_have_count(1)
    row = page.locator('.srow[data-vid="v1"]')
    row.locator('.pl-cover').hover()
    expect(row.get_by_role('button', name='Play One', exact=True)).to_have_css('opacity', '1')
    page.screenshot(path=Path(request.config.getoption('output')) / 'ordinary-album-song-play.png')
    with page.expect_response('**/api/music/play'):
        row.get_by_role('button', name='Play One', exact=True).click()
    assert plays == [{'kind': 'track', 'id': store.tracks.recording_for_source('v1')}]
    expect(page).to_have_url(f'{live_album_app}/album?browse=MPREb_x')
    assert len(page.context.pages) == 1
