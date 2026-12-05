"""Album saving through the artist page, with a controlled provider."""
import socket
from pathlib import Path
from threading import Event

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import FakeClient
from tests.live_server import LiveServer
from yt_playlist.web.app import create_app

pytestmark = pytest.mark.browser


class AlbumClient(FakeClient):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.rated = []
        self.saved = False
        self.entered = Event()
        self.release = Event()
        self.release.set()
        self.lose_reply = False

    def get_album(self, browse_id):
        return {"audioPlaylistId": "PLAUDIO", "title": "The Album", "type": "Album",
                "likeStatus": 'LIKE' if self.saved else 'INDIFFERENT',
                "artists": [{"name": "Artist X"}], "year": "2001", "thumbnails": [],
                "tracks": [{"videoId": "v1", "title": "SongA", "duration": "3:20",
                            "artists": [{"name": "Artist X"}]},
                           {"videoId": "v2", "title": "SongB", "duration": "3:00"}]}

    def rate_playlist(self, playlist_id, rating):
        self.rated.append((playlist_id, rating))
        self.entered.set()
        assert self.release.wait(45), 'Provider test gate was not released'
        self.saved = rating == 'LIKE'
        if self.lose_reply:
            raise TimeoutError('Provider applied write, reply lost')


@pytest.fixture
def live_artist_app(store):
    iid = store.accounts.upsert_account("Main", None, True)
    other = store.accounts.upsert_account("Other", "other", False)
    pid = store.playlists.upsert_playlist(iid, "PL1", "Mix", 1, "h", 1.0)
    track = store.tracks.upsert_track("v1", "SongA", "Artist X", "The Album", 200, 1, album_browse_id="MPREb_x")
    store.playlists.set_playlist_tracks(pid, [track])
    clients = {iid: AlbumClient(), other: AlbumClient()}
    app = create_app(store, lambda: clients, now_fn=lambda: 1.0, background_work=False)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        with LiveServer(server, sockets=[sock]):
            yield {"base": f"http://127.0.0.1:{port}", "store": store, "iid": iid, "other": other, "clients": clients}


@pytest.mark.parametrize('initial_saved', [False, True])
@pytest.mark.parametrize('width', [1440, 1920])
def test_album_change_updates_immediately_in_place_and_persists(live_artist_app, page, initial_saved, width):
    app = live_artist_app
    remote = app['clients'][app['iid']]
    remote.saved = initial_saved
    if initial_saved:
        app['store'].collection.add_saved_album({'browse': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X'}, account_id=app['iid'])
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(f"{live_artist_app['base']}/artist?name=Artist%20X")
    action = page.get_by_role('button', name='Unsave' if initial_saved else 'Save', exact=True)
    expect(action).to_be_visible()
    page.evaluate('''() => Promise.all(document.getAnimations().filter(
        animation => Number.isFinite(animation.effect.getTiming().iterations)
    ).map(animation => animation.finished.catch(() => {})))''')
    page.evaluate("document.body.style.minHeight = '1800px'; window.scrollTo({top: 100, behavior: 'instant'}); window.albumDocument = document; window.albumRow = document.querySelector('[data-album-library]').closest('tr')")
    action.scroll_into_view_if_needed()
    # Playwright may scroll a low row into view before clicking. Measure from
    # pointerdown, before the app handles the action, rather than that setup scroll.
    page.evaluate("window.addEventListener('pointerdown', () => {window.albumClickScroll = scrollY}, {capture: true, once: true})")
    page.screenshot(path=f'/tmp/tuneconsole-dev-2007-{width}-{initial_saved}-before.png')
    remote.release.clear()
    try:
        action.click()
        scroll = page.evaluate('window.albumClickScroll')
        assert remote.entered.wait(10)
        changed = page.get_by_role('button', name='Save' if initial_saved else 'Unsave', exact=True)
        expect(changed).to_be_visible()
        expect(changed).to_be_disabled()
        assert ('MPREb_x' in app['store'].collection.saved_album_ids()) is initial_saved
        assert page.evaluate('document === window.albumDocument && document.querySelector("[data-album-library]").closest("tr") === window.albumRow')
        assert page.evaluate('scrollY') == scroll
        page.screenshot(path=f'/tmp/tuneconsole-dev-2007-{width}-{initial_saved}-pending.png')
    finally:
        remote.release.set()
    expect(changed).to_be_enabled()
    assert page.evaluate('document === window.albumDocument && scrollY') == scroll
    assert remote.rated == [('PLAUDIO', 'INDIFFERENT' if initial_saved else 'LIKE')]
    page.screenshot(path=f'/tmp/tuneconsole-dev-2007-{width}-{initial_saved}-confirmed.png')
    page.reload()
    expect(page.get_by_role('button', name='Save' if initial_saved else 'Unsave', exact=True)).to_be_enabled()
    assert ('MPREb_x' in app['store'].collection.saved_album_ids()) is not initial_saved


@pytest.mark.parametrize('initial_saved', [False, True])
def test_uncertain_change_survives_reload_and_checks_without_replaying(live_artist_app, page, initial_saved):
    app = live_artist_app
    remote = app['clients'][app['iid']]
    remote.saved = initial_saved
    remote.lose_reply = True
    if initial_saved:
        app['store'].collection.add_saved_album({'browse': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X'}, account_id=app['iid'])
    page.goto(f"{app['base']}/artist?name=Artist%20X")
    # Drop confirmation reads until after reload, simulating a disconnected client.
    page.route('**/collection/album-state?*saved=*', lambda route: route.abort())
    page.get_by_role('button', name='Unsave' if initial_saved else 'Save', exact=True).click()
    expect(page.get_by_role('button', name='Check library change', exact=True)).to_be_enabled()
    assert len(remote.rated) == 1
    assert ('MPREb_x' in app['store'].collection.saved_album_ids()) is initial_saved
    page.reload()
    check = page.get_by_role('button', name='Check library change', exact=True)
    expect(check).to_be_enabled()
    page.unroute('**/collection/album-state?*saved=*')
    check.click()
    expect(page.get_by_role('button', name='Save' if initial_saved else 'Unsave', exact=True)).to_be_enabled()
    assert len(remote.rated) == 1
    assert ('MPREb_x' in app['store'].collection.saved_album_ids()) is not initial_saved
    page.reload()
    expect(page.get_by_role('button', name='Save' if initial_saved else 'Unsave', exact=True)).to_be_enabled()


@pytest.mark.parametrize('path', ['/artist?name=Artist%20X', '/albums?view=saved'])
@pytest.mark.parametrize('width', [1440, 1920])
def test_one_unsave_removes_both_accounts_in_place_without_a_dialog(live_artist_app, page, request, path, width):
    app = live_artist_app
    for owner in (app['iid'], app['other']):
        app['store'].collection.add_saved_album({'browse': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X'}, account_id=owner)
        app['clients'][owner].saved = True
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(app['base'] + path)
    action = page.get_by_role('button', name='Unsave', exact=True)
    expect(action).to_be_visible()
    page.evaluate('''() => Promise.all(document.getAnimations().filter(
        animation => Number.isFinite(animation.effect.getTiming().iterations)
    ).map(animation => animation.finished.catch(() => {})))''')
    page.evaluate("document.body.style.minHeight = '1800px'; window.scrollTo({top: 100, behavior: 'instant'}); window.albumDocument = document; window.albumRow = document.querySelector('[data-album-library]').closest('tr')")
    # Initial click positioning can keep scrolling after pointerdown even when
    # submission is blocked. Settle that setup before measuring the app action.
    action.scroll_into_view_if_needed()
    page.evaluate("window.addEventListener('pointerdown', () => {window.albumClickScroll = scrollY}, {capture: true, once: true})")
    app['clients'][app['iid']].release.clear()
    try:
        action.click()
        scroll = page.evaluate('window.albumClickScroll')
        assert app['clients'][app['iid']].entered.wait(10)
        changed = page.get_by_role('button', name='Save', exact=True)
        expect(changed).to_be_visible()
        expect(changed).to_be_disabled()
        expect(page.get_by_role('dialog', name='Unsave album', exact=True)).to_have_count(0)
        assert page.evaluate('document === window.albumDocument && document.querySelector("[data-album-library]").closest("tr") === window.albumRow')
        assert page.evaluate('scrollY') == scroll
        destination = 'artist' if path.startswith('/artist') else 'albums'
        page.screenshot(path=Path(request.config.getoption('output')) / f'unsave-{destination}-{width}-pending.png', full_page=True)
    finally:
        app['clients'][app['iid']].release.set()
    expect(changed).to_be_enabled()
    assert page.evaluate('scrollY') == scroll
    assert app['store'].collection.saved_album_ids() == set()
    assert all(remote.rated == [('PLAUDIO', 'INDIFFERENT')] for remote in app['clients'].values())
    page.screenshot(path=Path(request.config.getoption('output')) / f'unsave-{destination}-{width}-confirmed.png', full_page=True)
    page.reload()
    if path.startswith('/artist'):
        expect(page.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    else:
        expect(page.locator('[data-album-library="MPREb_x"]')).to_have_count(0)


def test_uncertain_multi_account_unsave_survives_reload_and_main_account_change(live_artist_app, page, request):
    app = live_artist_app
    original = dict(app['clients'])
    for owner, remote in original.items():
        app['store'].collection.add_saved_album({'browse': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X'}, account_id=owner)
        remote.saved = True
        remote.lose_reply = True
    page.goto(f"{app['base']}/artist?name=Artist%20X")
    page.route('**/collection/album-state?*saved=*', lambda route: route.abort())
    page.get_by_role('button', name='Unsave', exact=True).click()
    check = page.get_by_role('button', name='Check library change', exact=True)
    expect(check).to_be_enabled()
    assert all(remote.rated == [('PLAUDIO', 'INDIFFERENT')] for remote in original.values())
    assert len(app['store'].collection.saved_album_owners('MPREb_x')['MPREb_x']) == 2
    page.reload()
    expect(check).to_be_enabled()
    app['store'].accounts.upsert_account('Main', None, False)
    new_main = app['store'].accounts.upsert_account('New main', 'new', True)
    app['clients'][new_main] = AlbumClient()
    del app['clients'][app['iid']]
    page.unroute('**/collection/album-state?*saved=*')
    check.click()
    expect(check).to_be_enabled()
    # The unavailable first target must not block confirmation for the second.
    assert [owner['account_id'] for owner in app['store'].collection.saved_album_owners('MPREb_x')['MPREb_x']] == [app['iid']]
    assert page.evaluate("JSON.parse(sessionStorage.getItem('album-library-pending:MPREb_x')).accounts") == [app['iid']]
    page.reload()
    expect(check).to_be_enabled()
    app['clients'][app['iid']] = original[app['iid']]
    check.click()
    expect(page.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    assert app['store'].collection.saved_album_ids() == set()
    assert all(remote.rated == [('PLAUDIO', 'INDIFFERENT')] for remote in original.values())
    assert app['clients'][new_main].rated == []
    assert page.evaluate("sessionStorage.getItem('album-library-pending:MPREb_x')") is None
    page.screenshot(path=Path(request.config.getoption('output')) / 'unsave-multi-account-reconciled.png', full_page=True)
    page.reload()
    expect(page.get_by_role('button', name='Save', exact=True)).to_be_enabled()
