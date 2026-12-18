"""Live Merge editing, job receipts and saved results through Apply."""
import json
import socket
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

import pytest
import uvicorn
from playwright.sync_api import expect

from yt_playlist.web.app import create_app
from tests.conftest import FakeClient, _track
from tests.live_server import LiveServer
from tests.browser.quiet_action_support import action_evidence, assert_quiet_action

pytestmark = pytest.mark.browser


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def live_merge_app(monkeypatch, tmp_path, store):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    s = store
    iid = s.accounts.upsert_account("Main", None, True)
    a = s.playlists.upsert_playlist(iid, "PLA", "Mix A", 2, "h", 1.0)
    b = s.playlists.upsert_playlist(iid, "PLB", "Mix B", 1, "h", 1.0)
    t1 = s.tracks.upsert_track("v1", "Alpha Song", "X", None, None, 1)
    t2 = s.tracks.upsert_track("v2", "Beta Song", "X", None, None, 1)
    s.playlists.set_playlist_tracks(a, [t1, t2]); s.playlists.set_playlist_tracks(b, [t1])
    client = FakeClient(tracks={"PLA": [_track("v1", "Alpha Song", "X"), _track("v2", "Beta Song", "X")],
                                "PLB": [_track("v1", "Alpha Song", "X")]})
    app = create_app(s, lambda: {iid: client}, now_fn=lambda: 1.0, background_work=False)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    with LiveServer(server):
        yield {"base": f"http://127.0.0.1:{port}", "ids": f"{a},{b}", "store": s,
               "client": client, "ctx": app.state.ctx, "iid": iid}


@pytest.mark.parametrize('width', [1440, 1920])
def test_merge_groups_misspelled_versions_and_can_keep_both(live_merge_app, page, width):
    case = live_merge_app
    page.set_viewport_size({'width': width, 'height': 1000})
    store = case['store']
    a, b = map(int, case['ids'].split(','))
    long = store.tracks.upsert_track('long', 'L&G Psychedelic', 'Almunia', None, 377, 1)
    short = store.tracks.upsert_track('short', 'L&G Psychedlic', 'Almunia', None, 354, 1)
    other = store.tracks.upsert_track('other', 'Electro Blues', 'Almunia', None, 289, 1)
    store.playlists.set_playlist_tracks(a, [other, long])
    store.playlists.set_playlist_tracks(b, [short, other])
    page.goto(f"{case['base']}/merge?ids={case['ids']}&return=/cleanup%23near")
    last = page.locator('#merge-body .alt-group-first + .alt-group-last')
    expect(last).to_contain_text('6:17')
    first = page.locator('#merge-body .alt-group-first')
    expect(first).to_contain_text('5:54')
    for chosen, other_version in ((first, last), (last, first)):
        chosen.get_by_role('button', name='Only').click()
        expect(chosen.get_by_role('checkbox')).to_be_checked()
        expect(chosen.get_by_role('button', name='Only')).to_be_disabled()
        expect(other_version.get_by_role('checkbox')).not_to_be_checked()
        expect(other_version.get_by_role('button', name='Only')).to_be_enabled()
        # Fading and text decorations on ancestors also affect the working button.
        expect(other_version).to_have_css('opacity', '1')
        assert other_version.evaluate("""row => [...row.querySelectorAll('*')].filter(el => {
            const style = getComputedStyle(el);
            return style.opacity !== '1' || style.textDecorationLine.includes('line-through');
        }).map(el => el.outerHTML)""") == []
        expect(page.get_by_role('row').filter(has_text='Electro Blues').get_by_role('checkbox')).to_be_checked()
    first.get_by_role('checkbox').check()
    expect(page.get_by_text('3 / 3')).to_be_visible()
    page.get_by_role('button', name='Apply', exact=True).click()
    page.wait_for_url('**/cleanup?**#near')
    assert [e['primary_video_id'] for e in store.playlists.device_playlist(a)['entries']] == [
        'short', 'long', 'other']


@pytest.mark.parametrize('delivery,width', [('normal', 1440), ('lost-receipt', 1920), ('interrupted-poll', 1440)])
def test_merge_receipt_waits_visibly_then_renders_the_saved_edit(live_merge_app, page, request, delivery, width):
    case = live_merge_app
    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(f"{case['base']}/merge?ids={case['ids']}")
    expect(page.locator('#merge-body input[type=checkbox]').first).to_be_enabled()
    posts, receipts = [], []
    page.on('request', lambda request: posts.append(request.url)
            if request.method == 'POST' and '/merge/update?' in request.url else None)
    if delivery == 'lost-receipt':
        def lose_receipt(route):
            if route.request.method != 'POST':
                route.continue_()
                return
            response = route.fetch()
            receipts.append(response.status)
            route.abort('failed')
        page.route('**/merge/update?ids=*', lose_receipt)

    held, released = Event(), Event()

    def hold_writer():
        held.set()
        assert released.wait(30), 'Test did not release the writer'

    holding = case['ctx'].work.submit(hold_writer)
    assert held.wait(5)
    output = Path(request.config.getoption('output'))
    try:
        with page.expect_response(lambda response: response.request.method == 'GET'
                                  and '/merge/update?' in response.url and response.status == 202):
            page.locator('#merge-body input[type=checkbox]').first.uncheck()
        expect(page.locator('.merge-fields')).to_have_attribute('aria-busy', 'true')
        expect(page.locator('.merge-count .spinner')).to_be_visible()
        expect(page.get_by_role('button', name='Apply', exact=True)).to_be_disabled()
        expect(page.locator('#merge-body input[type=checkbox]').last).to_be_disabled()
        expect(page.get_by_text('Alpha Song', exact=True)).to_be_visible()
        expect(page.get_by_text('Beta Song', exact=True)).to_be_visible()
        expect(page.get_by_text('2 / 2', exact=True)).to_be_visible()
        expect(page.get_by_role('link', name='Back to cleanup')).to_be_visible()
        expect(page.locator('.topbar')).to_be_visible()
        page.screenshot(path=str(output / f'merge-waiting-{delivery}-{width}.png'), full_page=True)
        if delivery == 'interrupted-poll':
            with page.expect_request(lambda outgoing: outgoing.method == 'GET'
                                     and urlsplit(outgoing.url).path == '/merge'):
                page.route('**/merge/update?job_id=*', lambda route: route.abort('failed'))
            assert not holding.done()
            assert json.loads(case['store'].actions.get_draft(case['ids']).params_json)['excluded'] == []
            expect(page.locator('.merge-count .spinner')).to_be_visible()
            expect(page.locator('.merge-fields')).to_have_attribute('aria-busy', 'true')
            expect(page.get_by_role('button', name='Apply', exact=True)).to_be_disabled()
            expect(page.locator('#merge-body input[type=checkbox]').last).to_be_disabled()
            expect(page.get_by_text('2 / 2', exact=True)).to_be_visible()
            page.screenshot(path=str(output / f'merge-reconciling-{delivery}-{width}.png'), full_page=True)
        released.set()
        holding.result(5)
        expect(page.get_by_text('1 / 2', exact=True)).to_be_visible()
        expect(page.locator('.merge-fields')).to_have_attribute('aria-busy', 'false')
        expect(page.locator('.merge-count .spinner')).to_be_hidden()
        expect(page.get_by_role('button', name='Apply', exact=True)).to_be_enabled()
        expect(page.locator('#merge-body input[type=checkbox]').first).not_to_be_checked()
        page.evaluate('''() => Promise.all(document.getAnimations().filter(animation =>
            Number.isFinite(animation.effect.getComputedTiming().iterations)
        ).map(animation => animation.finished.catch(() => {})))''')
        page.screenshot(path=str(output / f'merge-saved-{delivery}-{width}.png'), full_page=True)
        assert len(posts) == 1
        if delivery == 'lost-receipt':
            assert receipts == [202]
        draft = case['store'].actions.get_draft(case['ids'])
        assert json.loads(draft.params_json)['excluded'] == ['k:alpha song|x']
        page.reload()
        expect(page.get_by_text('1 / 2', exact=True)).to_be_visible()
        assert len(posts) == 1
        if delivery == 'normal':
            page.get_by_role('button', name='all', exact=True).click()
            expect(page.get_by_text('2 / 2', exact=True)).to_be_visible()
            page.get_by_role('radio', name='Update all', exact=False).check()
            expect(page.get_by_role('button', name='Apply', exact=True)).to_be_enabled()
            assert json.loads(case['store'].actions.get_draft(case['ids']).params_json)['keep'] == 'all'
            assert len(posts) == 3
    finally:
        released.set()
        holding.result(5)


def test_leaving_merge_stops_polling_without_canceling_the_accepted_edit(live_merge_app, page):
    case = live_merge_app
    page.goto(f"{case['base']}/merge?ids={case['ids']}")
    held, released = Event(), Event()

    def hold_writer():
        held.set()
        assert released.wait(30), 'Test did not release the writer'

    holding = case['ctx'].work.submit(hold_writer)
    assert held.wait(5)
    try:
        with page.expect_response(lambda response: response.request.method == 'GET'
                                  and '/merge/update?' in response.url and response.status == 202):
            page.locator('#merge-body input[type=checkbox]').first.uncheck()
        page.get_by_role('link', name='Back to cleanup').click()
        released.set()
        holding.result(5)
        page.wait_for_url('**/cleanup')
        expect(page.locator('#merge-body')).to_have_count(0)
        case['ctx'].work.command(lambda: None)
        expect(page.locator('#merge-body')).to_have_count(0)
        page.goto(f"{case['base']}/merge?ids={case['ids']}")
        expect(page.get_by_text('1 / 2', exact=True)).to_be_visible()
    finally:
        released.set()
        holding.result(5)


def test_failed_delivery_keeps_editor_and_source(live_merge_app, page, monkeypatch, action_evidence):
    from yt_playlist.library.ops import PlaylistOps
    client = live_merge_app["client"]
    calls = []

    def unavailable(*args, **kwargs):
        calls.append(1)
        raise TypeError('Private provider diagnostic')

    monkeypatch.setattr(PlaylistOps, 'apply_merge', unavailable)
    url = f"{live_merge_app['base']}/merge?ids={live_merge_app['ids']}"
    page.goto(url)
    with page.expect_response('**/merge?*'):
        with page.expect_response('**/merge/apply?*') as response:
            page.get_by_role("button", name="Apply", exact=True).click()
    assert response.value.status == 503 and response.value.body() == b''
    expect(page.locator('#toasts [role="alert"], #connection-error')).to_have_count(0)
    expect(page.get_by_role('button', name='Apply', exact=True)).to_be_enabled()
    assert calls == [1]
    assert_quiet_action(page)
    page.screenshot(path=action_evidence + '-merge-unexpected.png', full_page=True)
    expect(page).to_have_url(url)
    expect(page.locator("#merge-body")).to_be_visible()
    assert client.deleted == []
    assert live_merge_app["store"].actions.get_draft(live_merge_app["ids"]) is not None
    assert live_merge_app["store"].playlists.get_playlist(int(live_merge_app["ids"].split(",")[1])) is not None


def test_apply_disables_controls_while_in_flight_and_blocks_double_click(live_merge_app, page, monkeypatch):
    import threading
    from yt_playlist.library.ops import PlaylistOps

    entered, release = threading.Event(), threading.Event()
    original_apply = PlaylistOps.apply_merge
    calls = []

    def slow_apply(self, *args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return original_apply(self, *args, **kwargs)

    monkeypatch.setattr(PlaylistOps, 'apply_merge', slow_apply)
    posts = []
    page.on('request', lambda req: posts.append(req.url) if req.method == 'POST' and '/merge/apply' in req.url else None)
    url = f"{live_merge_app['base']}/merge?ids={live_merge_app['ids']}"
    page.goto(url)
    apply_btn = page.get_by_role('button', name='Apply', exact=True)
    try:
        apply_btn.click()
        assert entered.wait(5)
        expect(apply_btn).to_be_disabled()
        expect(page.locator('#merge-body fieldset.merge-fields')).to_have_attribute('aria-busy', 'true')
        # A second click cannot fire a competing Apply request while the first is in flight.
        apply_btn.click(force=True)
    finally:
        release.set()
    page.wait_for_url('**/cleanup?**')
    expect(page.get_by_text('Merged into', exact=False)).to_be_visible()
    expect(page.get_by_text('Choose at least two existing playlists to merge.', exact=False)).to_have_count(0)
    assert calls == [1] and len(posts) == 1


def test_merge_returns_to_the_cleanup_list_before_and_after_applying(live_merge_app, page, request):
    base = live_merge_app["base"]
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.goto(f"{base}/cleanup")
    review = page.get_by_role("region", name="Overlaps", exact=True).get_by_role("link", name="Review", exact=True)
    expect(review).to_be_visible()
    expect(review.locator("svg")).to_have_count(0)
    page.screenshot(path=str(Path(request.config.getoption("output")) / "cleanup-overlap.png"), animations="disabled")
    review.click()
    back = page.get_by_role("link", name="Back to cleanup")
    expect(back).to_be_visible()
    expect(back).to_have_attribute("href", "/cleanup#overlaps")
    expect(page.get_by_text("2 / 2")).to_be_visible()
    page.locator('input[type=checkbox]').first.uncheck()
    expect(page.get_by_text("1 / 2")).to_be_visible()
    back.click()
    page.wait_for_url("**/cleanup#overlaps")
    page.get_by_role("link", name="Review", exact=True).first.click()
    page.get_by_role("button", name="Apply", exact=True).click()
    page.wait_for_url("**/cleanup?**#overlaps")
    expect(page.get_by_text("Merged into", exact=False)).to_be_visible()


def test_merge_from_playlists_returns_to_playlists(live_merge_app, page):
    base = live_merge_app["base"]
    page.goto(f"{base}/playlists")
    table = page.locator(".playlist-table-card")
    for name in ("Mix A", "Mix B"):
        table.get_by_role("row").filter(has_text=name).get_by_role("checkbox").check()
    page.get_by_role("button", name="Merge", exact=True).click()
    expect(page.get_by_role("link", name="Back to playlists")).to_have_attribute("href", "/playlists")
    page.get_by_role("button", name="Apply", exact=True).click()
    page.wait_for_url("**/playlists?**")
    expect(table.get_by_role("row").filter(has_text="Mix A")).to_be_visible()
    expect(table.get_by_role("row").filter(has_text="Mix B")).to_have_count(0)


@pytest.mark.parametrize('kind', ['json', 'value'])
def test_provider_read_failure_does_not_block_local_merge_apply(
        live_merge_app, page, monkeypatch, kind, action_evidence):
    import json
    from tests.quiet_validation_support import DIAGNOSTIC

    case, store = live_merge_app, live_merge_app['store']
    url = f"{case['base']}/merge?ids={case['ids']}"
    page.goto(url)
    with page.expect_response('**/merge/update?*'):
        page.locator('input[type=checkbox]').first.uncheck()
    expect(page.get_by_text('1 / 2', exact=True)).to_be_visible()
    reads, posts = [], []

    def fail_read(playlist_id, limit=100):
        reads.append(playlist_id)
        if kind == 'json':
            raise json.JSONDecodeError(DIAGNOSTIC, '<html>unavailable</html>', 0)
        raise ValueError(DIAGNOSTIC)

    monkeypatch.setattr(case['client'], 'get_playlist', fail_read)
    page.on('request', lambda request: posts.append(request.url) if request.method == 'POST'
            and '/merge/' in request.url else None)
    with page.expect_response('**/merge/apply?*') as response:
        page.get_by_role('button', name='Apply', exact=True).click()
    assert response.value.status == 200
    page.wait_for_url('**/cleanup?**')
    expect(page.get_by_text('Merged into', exact=False)).to_be_visible()
    expect(page.locator('#toasts .toast-err, #connection-error')).to_have_count(0)
    expect(page.get_by_text(DIAGNOSTIC, exact=False)).to_have_count(0)
    assert len(posts) == 1 and '/merge/apply?' in posts[0]
    assert 'PLA' not in reads
    assert store.actions.get_draft(case['ids']) is None
    assert store.playlists.get_playlist(int(case['ids'].split(',')[1])) is None
    assert_quiet_action(page)
    page.screenshot(path=action_evidence + '-merge-provider-' + kind + '.png', full_page=True)


def test_lost_merge_deletion_receipt_finishes_apply_with_backup_and_single_attempt(
        live_merge_app, page, monkeypatch, action_evidence):
    import json
    import time
    from yt_playlist.core import fao

    case, client, store = live_merge_app, live_merge_app['client'], live_merge_app['store']
    page.set_viewport_size({'width': 1440, 'height': 1000})
    url = f"{case['base']}/merge?ids={case['ids']}"
    page.goto(url)
    posts, attempts = [], []
    original = client.delete_playlist

    def lose_receipt(remote):
        attempts.append(remote)
        original(remote)
        raise TimeoutError('Private deletion receipt diagnostic')

    monkeypatch.setattr(client, 'delete_playlist', lose_receipt)
    page.on('request', lambda request: posts.append(request.url) if request.method == 'POST'
            and '/merge/' in request.url else None)
    expect(page.get_by_text('A backup of any deleted playlist', exact=False)).to_have_count(0)
    with page.expect_response('**/merge/apply?*') as response:
        page.get_by_role('button', name='Apply', exact=True).click()
    assert response.value.status == 200
    page.wait_for_url('**/cleanup?**')
    expect(page.get_by_text('Merged into', exact=False)).to_be_visible()
    expect(page.get_by_text("Apply isn't confirmed.", exact=False)).to_have_count(0)
    assert len(posts) == 1
    assert store.actions.get_draft(case['ids']) is None
    assert store.playlists.get_playlist(int(case['ids'].split(',')[1])) is None
    action, = [item for item in store.actions.get_actions() if item.kind == 'apply_merge']
    # Background deletion runs once, loses the receipt after commit, and reconciles cleanly.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and store.actions.get_action(action.id).status != 'executed':
        time.sleep(0.05)
    assert attempts == client.deleted == ['PLB']
    action = store.actions.get_action(action.id)
    assert action.status == 'executed'
    deletion, = json.loads(action.undo_json)['deletions']
    assert deletion['phase'] == 'complete'
    backup = fao.read(deletion['backup']).bytes
    assert_quiet_action(page)
    page.screenshot(path=action_evidence + '-merge-recovered-delete.png', full_page=True, animations='disabled')
    page.reload()
    expect(page.get_by_text('Merged into', exact=False)).to_be_visible()
    assert len(attempts) == len(posts) == 1
    assert store.actions.get_action(action.id).undo_json == action.undo_json
    assert fao.read(deletion['backup']).bytes == backup
