"""Bulk selection, copy and deletion through the playlist library."""
import socket
import time
import json
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import FakeClient, _track
from tests.live_server import LiveServer
from tests.browser.quiet_action_support import action_evidence
from tests.test_saved_album_snapshot import _production_client
from yt_playlist.core import paths
from yt_playlist.integrations.youtube_music_errors import PlaylistSnapshot
from yt_playlist.web.app import create_app

pytestmark = pytest.mark.browser


@pytest.fixture
def live_pl_app(tmp_path, monkeypatch, store, request):
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    iid = store.accounts.upsert_account("Main", None, True)
    client_tracks = {}
    for suffix, title, song, artist in [("A", "Alpha", "SongA", "X"),
                                       ("B", "Beta", "SongB", "Y"),
                                       ("G", "Gamma", "SongC", "Z")]:
        video = f"v{len(client_tracks) + 1}"
        pid = store.playlists.upsert_playlist(iid, f"PL{suffix}", title, 1, "h", 1.0)
        store.playlists.set_playlist_tracks(pid, [store.tracks.upsert_track(video, song, artist, None, None, 1)])
        client_tracks[f"PL{suffix}"] = [_track(video, song, artist)]
    client = FakeClient(tracks=client_tracks)
    if getattr(request, 'param', False):
        before_delete = client.get_playlist('PLB', limit=None)
        get_playlist = client.get_playlist
        raw, _ = _production_client([
            {'responseContext': {}, 'trackingParams': 'context', 'microformat': {}}])
        reads = []

        def delayed_readback(playlist_id, limit=100):
            if playlist_id != 'PLB' or not client.deleted:
                return get_playlist(playlist_id, limit)
            reads.append(playlist_id)
            return before_delete if len(reads) == 1 else raw.get_playlist(playlist_id, limit=limit)

        monkeypatch.setattr(client, 'get_playlist', delayed_readback)
        monkeypatch.setattr(client, 'get_library_playlists', lambda limit=None: PlaylistSnapshot(
            {'playlistId': identity} for identity in client_tracks if identity not in client.deleted))
    app = create_app(store, lambda: {iid: client}, now_fn=lambda: 2_000_000)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        with LiveServer(server, sockets=[sock]):
            yield f"http://127.0.0.1:{port}"
    if getattr(request, 'param', False):
        assert client.deleted == ['PLB'] and reads == ['PLB', 'PLB']


def _select(page, title):
    page.locator(".playlist-table-card").get_by_role("row").filter(has_text=title).get_by_role("checkbox").check()


def _capture(page, path):
    page.evaluate('document.fonts.ready')
    expect(page.locator('main')).to_have_css('opacity', '1')
    page.screenshot(path=path, full_page=True)


@pytest.mark.parametrize('live_pl_app', [False, True], indirect=True, ids=['immediate', 'delayed'])
def test_delete_removes_playlists_after_reload(live_pl_app, page, store, action_evidence):
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.goto(f"{live_pl_app}/playlists")
    _select(page, "Beta")
    _capture(page, action_evidence + '-delete-selected.png')
    page.get_by_role("button", name="Delete", exact=True).click()
    expect(page.get_by_role("link", name="Beta", exact=True)).to_have_count(0)
    expect(page.get_by_role("group", name="Playlist action result")).to_have_count(0)
    expect(page.get_by_role("link", name="Alpha", exact=True)).to_be_visible()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not store.actions.playlist_deletions('executed'):
        time.sleep(0.05)
    assert store.actions.playlist_deletions('executed')
    page.reload()
    expect(page.get_by_role("link", name="Beta", exact=True)).to_have_count(0)
    expect(page.get_by_role("link", name="Play Beta", exact=True)).to_have_count(0)
    expect(page.get_by_role("link", name="Alpha", exact=True)).to_be_visible()
    assert {item.title for item in store.playlists.get_playlists()} == {"Alpha", "Gamma"}
    _capture(page, action_evidence + '-delete-reloaded.png')


@pytest.mark.parametrize('mirrored', [False, True])
def test_delete_then_action_log_undo_keeps_local_source_choice(
        live_pl_app, page, store, tmp_path, mirrored, pytestconfig):
    from tests.test_playlist_mirroring import _local
    from tests.test_playlist_delete_undo import _choices

    page.set_viewport_size({'width': 1440, 'height': 1000})
    destination = Path(pytestconfig.getoption('--output'))
    destination.mkdir(parents=True, exist_ok=True)
    page.clock.install()

    def settled_capture(name):
        page.clock.fast_forward(1000)
        page.wait_for_function('''() => document.getAnimations().every(animation =>
            animation.effect.getComputedTiming().iterations === Infinity ||
            animation.playState === 'finished' || animation.playState === 'idle')''')
        _capture(page, destination / name)

    local = _local(store, tmp_path)
    if mirrored:
        playlist = next(item for item in store.playlists.get_playlists() if item.title == 'Beta')
        saved = store.playlists.device_playlist(playlist.id)
        store.playlists.edit_device_playlist(playlist.id, saved['content_hash'], 'append',
                                             added=[(*local, 'local', local[0])])
    else:
        pid = store.playlists.create_device_playlist('Local saved songs', [(*local, 'local', local[0])])
        playlist = store.playlists.get_playlist(pid)
    expected = _choices(store, playlist.id)
    page.goto(live_pl_app)
    welcome = page.get_by_role('dialog', name='A better way to listen to music.')
    expect(welcome).to_be_visible()
    welcome.get_by_role('button', name='Explore my festival', exact=True).click()
    expect(welcome).not_to_be_visible()
    page.get_by_role('navigation').get_by_role('link', name='Playlists', exact=True).click()
    expect(page.get_by_role('heading', name='Playlists', exact=True)).to_be_visible()
    _select(page, playlist.title)
    page.get_by_role('button', name='Delete', exact=True).click()
    expect(page.get_by_role('link', name=playlist.title, exact=True)).to_have_count(0)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        actions = [action for action in store.actions.get_actions()
                   if action.kind == 'delete_playlist' and action.status == 'executed'
                   and json.loads(action.params_json).get('playlist_id') == playlist.id]
        if actions:
            break
        time.sleep(0.05)
    assert len(actions) == 1
    action = actions[0]
    assert store.playlists.get_playlist(playlist.id) is None
    page.get_by_role('button', name='Tools', exact=True).click()
    expect(page.get_by_role('link', name='Audit', exact=True)).to_be_visible()
    settled_capture(f'delete-undo-tools-{mirrored}.png')
    page.get_by_role('link', name='Audit', exact=True).click()
    page.get_by_role('link', name='Action Log', exact=True).click()
    undo = page.locator(f'form[action="/undo/{action.id}"]').get_by_role('button', name='Undo', exact=True)
    expect(undo).to_be_visible()
    settled_capture(f'delete-undo-action-log-{mirrored}.png')
    with page.expect_response(lambda response: response.url.endswith(f'/undo/{action.id}')
                              and response.request.method == 'POST'):
        undo.click()
    expect(page.get_by_role('button', name='Resume Undo', exact=True)).to_have_count(0)
    assert store.actions.get_action(action.id).status == 'undone'
    restored = next(item for item in store.playlists.get_playlists() if item.title == playlist.title)
    assert _choices(store, restored.id) == expected
    page.goto(f'{live_pl_app}/playlist/{restored.id}')
    expect(page.get_by_role('heading', name=playlist.title, exact=True)).to_be_visible()
    expect(page.get_by_role('link', name='local-only', exact=True).first).to_be_visible()
    settled_capture(f'delete-undo-mirrored-{mirrored}.png')


def test_failed_youtube_delete_card_retries_from_home(live_pl_app, page, store, monkeypatch, action_evidence):
    page.set_viewport_size({'width': 1440, 'height': 1000})
    store.onboarding_progress.record(1, setup_complete=True)
    original = FakeClient.delete_playlist
    reject = [True]

    def delete(self, playlist_id):
        if reject[0]:
            return {'status': 'STATUS_FAILED'}
        return original(self, playlist_id)

    monkeypatch.setattr(FakeClient, 'delete_playlist', delete)
    page.goto(f'{live_pl_app}/playlists')
    _select(page, 'Beta')
    page.get_by_role('button', name='Delete', exact=True).click()
    expect(page.get_by_role('link', name='Beta')).to_have_count(0)
    deadline = time.monotonic() + 5
    failed = []
    while time.monotonic() < deadline:
        failed = [action for action in store.actions.playlist_deletions('delete_failed')
                  if json.loads(action.undo_json)['deletions'][0].get('confirmed_present') is True]
        if failed:
            break
        time.sleep(0.05)
    assert failed
    page.goto(live_pl_app + '/?panel=notices')
    expect(page.get_by_role('region', name='Needs attention').get_by_role('button', name='Retry deletion')).to_be_visible()
    _capture(page, action_evidence + '-confirmed-delete-failure.png')
    reject[0] = False
    page.get_by_role('region', name='Needs attention').get_by_role('button', name='Retry deletion').click()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not store.actions.playlist_deletions('executed'):
        time.sleep(0.05)
    assert store.actions.playlist_deletions('executed')
    page.goto(live_pl_app + '/?panel=notices')
    expect(page.get_by_role('button', name='Retry deletion')).to_have_count(0)
    _capture(page, action_evidence + '-delete-retry-complete.png')


def test_shift_click_selects_range(live_pl_app, page):
    page.goto(f"{live_pl_app}/playlists")
    _select(page, "Alpha")
    row = page.get_by_role("row").filter(has_text="Gamma")
    row.get_by_role("checkbox").click(modifiers=["Shift"])
    expect(page.get_by_text("3 selected")).to_be_visible()
    for title in ("Alpha", "Beta", "Gamma"):
        expect(page.get_by_role("row").filter(has_text=title).get_by_role("checkbox")).to_be_checked()


def test_copy_creates_new_playlist_after_reload(live_pl_app, page, store, action_evidence):
    from tests.test_playlist_delete_undo import _choices

    source = next(item for item in store.playlists.get_playlists() if item.title == 'Alpha')
    expected = _choices(store, source.id)
    assert expected
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.goto(f"{live_pl_app}/playlists")
    _select(page, "Alpha")
    page.get_by_role("button", name="Copy", exact=True).click()
    inp = page.get_by_placeholder("New playlist name")
    inp.fill("Alpha Copy")
    inp.press("Enter")
    table = page.locator(".playlist-table-card")
    expect(table.get_by_role("link", name="Alpha Copy", exact=True)).to_be_visible()
    expect(page.get_by_role("region", name="New playlists").get_by_role("link", name="Alpha Copy", exact=True)).to_be_visible()
    page.reload()
    title = table.get_by_role("link", name="Alpha Copy", exact=True)
    expect(title).to_be_visible()
    copied = next(item for item in store.playlists.get_playlists() if item.title == 'Alpha Copy')
    assert copied.id != source.id
    assert _choices(store, copied.id) == expected
    assert _choices(store, source.id) == expected
    row = table.get_by_role("row").filter(has=page.get_by_role("link", name="Alpha Copy", exact=True))
    row.locator(".playlist-art-cell").hover()
    play = row.get_by_role("link", name="Play Alpha Copy", exact=True)
    expect(play).to_be_visible()
    expect(play).to_have_attribute("href", title.get_attribute("href"))
    expect(play).to_have_css('opacity', '1')
    _capture(page, action_evidence + '-copy-reloaded-hover.png')
    requests = []

    def playback(route):
        requests.append(route.request.post_data_json)
        route.fulfill(json={'status': 'playing'})

    # Check the real thumbnail handler without controlling installed audio.
    page.route('**/api/music/play', playback)
    list_url = page.url
    with page.expect_response('**/api/music/play'):
        play.click()
    assert requests == [{'kind': 'playlist', 'id': copied.id, 'start_index': 0}]
    expect(page).to_have_url(list_url)
    title.click()
    expect(page.get_by_role("heading", name="Alpha Copy", exact=True)).to_be_visible()
    expect(page.get_by_role('link', name='SongA', exact=True).first).to_be_visible()
    _capture(page, action_evidence + '-copy-detail.png')
