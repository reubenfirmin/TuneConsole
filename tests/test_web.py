"""Application shell, local-host guards, navigation, search and toasts."""
import json

from fastapi.testclient import TestClient
from yt_playlist.web.app import create_app
from tests.conftest import FakeClient
from tests.web_support import _client

def test_home_renders_toast_from_query_param(store):
    iid = store.accounts.upsert_account("main", None, True)
    app = create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1000.0)
    c = TestClient(app, base_url="http://127.0.0.1")
    html = c.get("/?toast=You%E2%80%99re+authenticated+again.").text
    assert "toast-ok" in html and "authenticated again" in html
    assert "toast-ok" not in c.get("/").text          # absent without the param

def test_auth_expired_shows_reauth_banner(store, monkeypatch):
    from yt_playlist.controllers import library_synchronization as sync
    from yt_playlist.util.retry import with_retry

    # Keep the real failed requests, retry policy, sync job and rendered banner;
    # elapsed retry delays are covered by the retry owner's clock checks.
    monkeypatch.setattr(sync, "with_retry", lambda fn, **kwargs:
                        with_retry(fn, sleep=lambda _: None, **kwargs))
    class Expired:   # a client whose session has lapsed
        def get_library_playlists(self, limit=None):
            raise RuntimeError("Server returned HTTP 401: Unauthorized")
    iid = store.accounts.upsert_account("main", None, True)
    app = create_app(store, lambda: {iid: Expired()}, now_fn=lambda: 1.0,
                     background_work=False)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        assert app.state.ctx.auth_expired == {}          # nothing wrong before a sync
        assert "authBanner([])" in c.get("/").text       # banner seeded empty (hidden)
        jid = c.post("/sync").json()["job_id"]
        with c.stream("GET", f"/sync/events/{jid}") as s:
            "".join(s.iter_text())                        # drain to completion
        assert app.state.ctx.auth_expired == {iid: "main"}        # flagged for re-auth
        assert 'authBanner(["main"])' in c.get("/").text          # banner seeded with the label

def test_actions_route_renders(store):
    store.accounts.upsert_account("main", None, True)
    store.actions.record_action("merge", "{}", "[]", "executed", "{}", 1.0)
    app = create_app(store, lambda: {}, now_fn=lambda: 1.0)
    c = TestClient(app)
    r = c.get("/actions")
    assert r.status_code == 200
    assert "<title>Action Log · TuneConsole</title>" in r.text
    assert "<h1>Action Log</h1>" in r.text
    assert "Audit Log" not in r.text
    assert "merge" in r.text.lower()


def test_action_log_hides_generated_creation_and_maintenance(store):
    store.accounts.upsert_account('main', None, True)
    generated = store.actions.record_action('copy_playlist',
        '{"source":"recommendations","group":"Generated","title":"Radio Session"}', '{}', 'executed', '{}', 3.)
    cleanup = store.actions.record_action('gc_generated', '{"title":"Background cleanup"}',
                                           '{}', 'executed', '{}', 2.)
    manual = store.actions.record_action('copy_playlist', '{"source":"recommendations","title":"My copy"}',
                                          '{}', 'executed', '{}', 1.)
    with _client(store, lambda: {}) as client:
        log = client.get('/actions')
        assert log.status_code == 200
        assert 'My copy' in log.text and f'/undo/{manual}"' in log.text
        assert 'copy_playlist</span>' not in log.text
        assert '>executed</span>' not in log.text
        assert 'Radio Session' not in log.text and 'Background cleanup' not in log.text
        for action_id in (generated, cleanup):
            assert f'/undo/{action_id}"' not in log.text
            assert client.post(f'/undo/{action_id}').status_code == 404
            assert store.actions.get_action(action_id).status == 'executed'


def test_action_log_describes_undone_playlist_copy_without_internal_id(store):
    store.accounts.upsert_account('main', None, True)
    copied = store.actions.record_action('copy_playlist',
        '{"source":"Saved Mix","title":"My copy"}', '{}', 'undone', '{}', 1.)
    store.actions.record_action('undo', json.dumps({'undid': copied}), '{}', 'executed', '{}', 2.)
    with _client(store, lambda: {}) as client:
        log = client.get('/actions')
        assert log.status_code == 200
        assert 'Undid playlist copy to “My copy”' in log.text
        assert 'undo of action #' not in log.text


def test_post_with_foreign_host_rejected(store):
    iid = store.accounts.upsert_account("main", None, True)
    app = create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0)
    c = TestClient(app, base_url="http://evil.example")   # DNS-rebound attacker host
    assert c.post("/sync").status_code == 400

def test_post_with_foreign_origin_rejected(store):
    iid = store.accounts.upsert_account("main", None, True)
    app = create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0)
    c = TestClient(app, base_url="http://127.0.0.1")
    # Host is local but the request was forged from another site -> blocked.
    r = c.post("/sync", headers={"origin": "https://evil.example"})
    assert r.status_code == 403

def test_post_with_local_origin_allowed(store):
    iid = store.accounts.upsert_account("main", None, True)
    fc = FakeClient(playlists=[], tracks={})
    app = create_app(store, lambda: {iid: fc}, now_fn=lambda: 1.0)
    c = TestClient(app, base_url="http://127.0.0.1")
    r = c.post("/sync", headers={"origin": "http://127.0.0.1"}, follow_redirects=False)
    assert r.status_code == 200  # starts a sync job (JSON), no longer a redirect
    with c.stream("GET", f"/sync/events/{r.json()['job_id']}") as events:
        "".join(events.iter_text())

def test_get_with_foreign_host_rejected(store):
    # DNS-rebinding guard applies to all HTTP requests, including sensitive GET routes.
    store.accounts.upsert_account("main", None, True)
    app = create_app(store, lambda: {}, now_fn=lambda: 1.0)
    c = TestClient(app, base_url="http://evil.example")
    assert c.get("/").status_code == 400


def test_vendored_assets_served_locally(store):
    app = create_app(store, lambda: {}, now_fn=lambda: 1.0)
    c = TestClient(app)
    for name in ("htmx.min.js", "alpine.min.js"):
        r = c.get(f"/static/vendor/{name}")
        assert r.status_code == 200 and len(r.content) > 1000

def test_no_external_cdn_in_pages(store):
    store.accounts.upsert_account("main", None, True)
    app = create_app(store, lambda: {}, now_fn=lambda: 1.0)
    c = TestClient(app)
    body = c.get("/cleanup").text
    assert "unpkg.com" not in body and "cdn.jsdelivr" not in body
    assert "/static/app-shell.js" in body and "vendor/htmx.min" in body


def test_tools_menu_has_one_playlist_organizer_for_any_identity_count(store):
    store.accounts.upsert_account("main", None, True)
    app = create_app(store, lambda: {}, now_fn=lambda: 1.0)
    c = TestClient(app)

    for multiple in (False, True):
        if multiple:
            store.accounts.upsert_account("other", "brand-2", False)
        menu = c.get("/").text.split('class="tools-pop"', 1)[1].split('</div>', 1)[0]
        assert menu.count('>Playlist organizer</a>') == 1
        assert '<a href="/move"' not in menu
        assert '>Cleanup</a>' not in menu
        organizer = c.get('/cleanup').text
        assert organizer.count('<h1>Playlist Organizer</h1>') == 1
        assert ('aria-label="Playlist Organizer sections"' in organizer) is multiple
        assert ('<a href="/move"' in organizer) is multiple


def test_audit_collects_its_screens_under_one_tools_entry(store):
    app = create_app(store, lambda: {}, now_fn=lambda: 1.0)
    client = TestClient(app)
    body = client.get("/").text
    menu = body.split('class="tools-pop"', 1)[1].split("</div>", 1)[0]

    assert '>Audit</a>' in menu
    assert menu.find('href="/setup"') < menu.find('href="/cleanup"')
    assert 'href="/genres"' not in menu
    assert menu.rfind('href="/enrich"') > menu.rfind('href="/setup"')
    assert '>Network</a>' not in menu
    assert '>Action Log</a>' not in menu
    for route, active in (('/network', 'Network'), ('/actions', 'Action Log')):
        page = client.get(route).text
        tabs = page.split('aria-label="Audit sections"', 1)[1].split('</nav>', 1)[0]
        assert f'>{active}</a>' in tabs
        assert tabs.count('aria-current="page"') == 1


def test_playlists_tab_renders(store):
    import asyncio

    from httpx import ASGITransport, AsyncClient

    iid = store.accounts.upsert_account("main", None, True)
    store.playlists.upsert_playlist(iid, "PLA", "Alpha", 3, "h", 1.0)
    app = create_app(store, lambda: {iid: FakeClient()}, now_fn=lambda: 1.0)

    async def check_pages():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            page = (await client.get("/playlists")).text
            assert "Playlists" in page and "playlistsTab(" in page
            assert 'href="/cleanup"' in page
            assert (await client.get("/cleanup")).status_code == 200
            assert (await client.get("/")).status_code == 200

    asyncio.run(check_pages())


def test_liked_songs_get_a_heart(store):
    iid = store.accounts.upsert_account("main", None, True)
    mix = store.playlists.upsert_playlist(iid, "PLM", "Mix", 2, "h", 1.0)
    lm = store.playlists.upsert_playlist(iid, "LM", "Liked Music", 1, "h", 1.0)   # the YouTube liked playlist
    loved = store.tracks.upsert_track("v1", "Loved", "A", "Al", 200, 1)
    store.playlists.set_playlist_tracks(mix, [loved, store.tracks.upsert_track("v2", "Plain", "B", "Al", 200, 1)])
    store.playlists.set_playlist_tracks(lm, [loved])

    liked = {t["video_id"]: t["liked"] for t in store.charts.playlist_tracks_detail(mix)}
    assert liked == {"v1": True, "v2": False}                       # song in LM is liked
    assert store.charts.artist_songs("A")[0]["liked"] is True             # and wherever the song appears
    c = _client(store, lambda: {iid: FakeClient()})
    assert "like-btn on" in c.get(f"/playlist/{mix}").text          # the liked song shows a filled heart


def test_remove_playlist_preserves_group(store):
    # Groups are user curation (not on YouTube). A removed/pruned playlist must keep its group so it
    # reattaches if the playlist comes back. Regression for the prune that wiped groups too.
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PLG", "Grouped", 1, "h", 1.0)
    store.playlists.set_playlist_group("PLG", "Workout")
    store.playlists.remove_playlist(a)
    assert store.playlists.get_playlist_groups() == {"PLG": "Workout"}      # survives removal
    store.playlists.upsert_playlist(iid, "PLG", "Grouped", 1, "h", 2.0)     # re-added on a later sync
    assert store.playlists.get_playlist_groups().get("PLG") == "Workout"    # grouping reattaches


def test_global_error_toasts_removed_from_shell(store):
    import jinja2
    store.accounts.upsert_account("main", None, True)
    app = create_app(store, lambda: {}, now_fn=lambda: 1.0)
    c = TestClient(app, base_url="http://127.0.0.1")
    html = c.get("/").text
    assert 'id="toasts"' not in html
    assert 'toast-err' not in html
    try:
        app.state.ctx.templates.env.get_template("_partials/error_toast.html")
    except jinja2.TemplateNotFound:
        pass
    else:
        raise AssertionError("_partials/error_toast.html should be removed")


def _seed_search(store):
    iid = store.accounts.upsert_account("main", None, True)
    r1 = store.tracks.upsert_track("r1", "Spektrum", "Ritmo", "Ritmo LP", None,
                            album_browse_id="MPREb_ritmolp")
    pl = store.playlists.upsert_playlist(iid, "PL1", "Late Night Drive", 1, "h", 0.0)
    store.playlists.set_playlist_tracks(pl, [r1])
    return iid


def test_omni_search_returns_results_partial(store):
    _seed_search(store)
    app = create_app(store, lambda: {}, now_fn=lambda: 1000.0)
    c = TestClient(app)
    r = c.get("/search/omni", params={"q": "ritmo"})
    assert r.status_code == 200
    assert '<div class="omni-head">Songs</div>' in r.text
    assert 'Spektrum' in r.text
    assert f"/artist?artist_id={store.artists.resolve('Ritmo')}" in r.text


def test_omni_search_short_query_renders_nothing(store):
    _seed_search(store)
    app = create_app(store, lambda: {}, now_fn=lambda: 1000.0)
    c = TestClient(app)
    r = c.get("/search/omni", params={"q": "r"})
    assert r.status_code == 200
    assert "omni-row" not in r.text       # no result rows for a 1-char query


def test_navbar_has_omni_search(store):
    app = create_app(store, lambda: {}, now_fn=lambda: 1000.0)
    c = TestClient(app)
    r = c.get("/")
    assert r.status_code == 200
    assert 'class="omni"' in r.text
    assert 'aria-controls="music-search"' in r.text
    assert 'id="music-search"' in r.text
