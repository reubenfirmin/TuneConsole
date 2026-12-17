"""Artist seed rings, accessible seed editing, and readable multi-seed canvas cards."""
import math
import json
import re

import numpy as np
import pytest
from playwright.sync_api import expect

from tests.prepared_fixture_support import prepared_template
from tests.browser.chart_canvas import check_canvas_recolor
from tests.browser.quiet_action_support import action_evidence  # noqa: F401
from tests.visual_support import capture
from yt_playlist.util.matching import identity_key


ARTISTS = ["Northern Lights and the Orchestra of Distant Stars",
           "The Extremely Long Artist Name from Another Hemisphere"]
SONG = "A very long song title that must wrap inside the central cluster without disappearing off to the right"
DATA = "Alpine.$data(document.querySelector('.cluster-page'))"


def seed_cluster_library(store):
    rows = []
    for a, artist in enumerate(ARTISTS + ["Related Artist"]):
        for i in range(12):
            title = SONG if a == 0 and i == 0 else f"Song {a}-{i}"
            store.tracks.upsert_track(f"v{a}-{i}", title, artist, f"Album {a}-{i // 2}", 180,
                               thumbnail="/static/nag/intro.webp")
            key = identity_key(title, artist)
            angle = math.radians(a * 65 + i)
            rows.append((key, np.array([math.cos(angle), math.sin(angle)], dtype=np.float32).tobytes()))
    store.rec_model.replace_rec_vectors(rows)


@pytest.fixture(scope='module')
def cluster_template(_pristine_current_schema):
    with prepared_template(_pristine_current_schema, seed_cluster_library) as template:
        yield template


@pytest.fixture
def store(store, cluster_template):
    cluster_template.restore(store)
    return store


@pytest.fixture
def cluster_library(store, live_app):
    return live_app


def _add(page, label, kind):
    page.get_by_role("textbox", name="Add artists, playlists, or songs to the central cluster").fill(label)
    page.locator(f".cluster-suggest li:has(.cs-kind.{kind})").filter(has_text=label).first.click()
    expect(page.locator(".cluster-center")).to_have_attribute("aria-busy", "false")


@pytest.mark.parametrize("setup_complete", [False, True])
def test_canvas_controls_fit_before_and_after_restore(page, cluster_library, store, setup_complete):
    if setup_complete:
        from yt_playlist.core.onboarding_progress import MAIN_PATH

        store.onboarding_progress.record(1, usable=MAIN_PATH, setup_complete=True)
    page.set_viewport_size({"width": 1440, "height": 1050})
    page.goto(f"{cluster_library}/clusters")
    _add(page, ARTISTS[0], "artist")
    toolbar = page.locator(".cluster-search-row")
    editor = page.get_by_role("region", name="Edit central cluster")
    for restored in (False, True):
        if restored:
            page.set_viewport_size({"width": 1920, "height": 1050})
            page.reload()
        expect(page.locator(".setup-banner")).to_be_visible(visible=not setup_complete)
        expect(page.locator(".cluster-center .cn-seed")).to_have_text(ARTISTS[0])
        expect(page.locator(".cluster-search.docked")).to_be_visible()
        # Check before any click can scroll an obscured control into view.
        for width in ((1440, 1920) if restored else (1920, 1440)):
            page.set_viewport_size({"width": width, "height": 1050})
            for control in (page.locator(".cluster-exit"), toolbar, page.locator(".cluster-savebar"),
                            page.locator(".cluster-zoombar")):
                expect(control).to_be_in_viewport(ratio=1)
            assert page.evaluate("window.scrollY") == 0
        toolbar.get_by_role("textbox", name="Add artists, playlists, or songs to the central cluster").click()
        toolbar.get_by_role("button", name="Edit seeds").click()
        expect(editor).to_be_visible()
        editor.get_by_role("button", name="Done").click()
        page.get_by_title("Fit / recenter").click()
        page.locator(".cluster-journey .cj-toggle").click()
        expect(page.locator(".cj-panel")).to_be_visible()
        page.locator(".cluster-journey .cj-toggle").click()

    toolbar.get_by_role("button", name="Trim").click()
    expect(page.locator(".cluster-mode strong").first).to_have_text("0")
    toolbar.get_by_role("button", name="Reset").click()
    expect(page.locator(".cluster-center")).to_be_hidden()
    page.locator(".cluster-exit").click()
    expect(page.locator(".cluster-page")).to_have_count(0)


@pytest.mark.parametrize("setup_complete", [False, True])
def test_save_bar_leaves_zoom_controls_clickable(page, cluster_library, store, setup_complete):
    if setup_complete:
        from yt_playlist.core.onboarding_progress import MAIN_PATH

        store.onboarding_progress.record(1, usable=MAIN_PATH, setup_complete=True)
    page.set_viewport_size({"width": 1000, "height": 768})
    page.goto(f"{cluster_library}/clusters")
    _add(page, ARTISTS[0], "artist")
    bar = page.locator(".cluster-savebar")
    for restored in (False, True):
        if restored:
            page.reload()
        expect(bar).to_be_visible()
        for width in (1000, 1024, 1280, 960):
            page.set_viewport_size({"width": width, "height": 768})
            bounds = bar.bounding_box()
            zoom = page.locator(".cluster-zoombar").bounding_box()
            assert bounds["x"] + bounds["width"] < zoom["x"], (width, bounds, zoom)
            assert abs(bounds["x"] * 2 + bounds["width"] - width) < 1
            assert bar.evaluate("el => el.scrollWidth <= el.clientWidth")
            assert page.locator(".cluster-zoombar button, .cluster-savebar .cta").evaluate_all("""
                buttons => buttons.length === 4 && buttons.every(button => {
                    const {x, y, width, height} = button.getBoundingClientRect();
                    return !button.disabled && button.contains(document.elementFromPoint(x + width/2, y + height/2));
                })
            """), width
        # Exercise the controls at the narrowest width and again after restore.
        for title in ("Zoom in", "Zoom out", "Fit / recenter"):
            page.get_by_title(title, exact=True).click()
        bar.get_by_role("button", name="Save playlist").click(trial=True)


@pytest.mark.parametrize("setup_complete", [False, True])
def test_empty_cluster_save_reason_stays_above_save_bar(page, cluster_library, store, setup_complete):
    if setup_complete:
        from yt_playlist.core.onboarding_progress import MAIN_PATH

        store.onboarding_progress.record(1, usable=MAIN_PATH, setup_complete=True)
    page.set_viewport_size({"width": 1440, "height": 1050})
    page.goto(f"{cluster_library}/clusters")
    _add(page, ARTISTS[0], "artist")
    bar = page.locator(".cluster-savebar")
    bar.locator('input[name="name"]').fill("Orchestra")
    page.get_by_role("button", name="Trim").click()
    expect(bar.locator(".cluster-mode strong").first).to_have_text("0")
    save = bar.get_by_role("button", name="Save playlist")
    save.click()
    result = page.locator("#cluster-save-result")
    reason = result.get_by_text("Keep at least one track to create a playlist.", exact=True)
    expect(reason).to_be_visible()
    for width, height in [(1440, 1050), (1000, 768), (800, 768)]:
        page.set_viewport_size({"width": width, "height": height})
        expect(result).to_be_in_viewport(ratio=1)
        bounds = result.bounding_box()
        assert bounds["y"] + bounds["height"] <= bar.bounding_box()["y"]
        assert reason.evaluate("""element => {
            const range = document.createRange();
            range.selectNodeContents(element);
            const end = Array.from(range.getClientRects()).at(-1);
            return element.contains(document.elementFromPoint(end.right - 6, end.y + end.height / 2));
        }""")
        save.click(trial=True)

    page.get_by_role("button", name="Reset", exact=True).click()
    _add(page, ARTISTS[1], "artist")
    bar.locator('input[name="name"]').fill("Hemisphere")
    page.get_by_title("Fit / recenter").click()
    expect(bar.locator(".cluster-mode strong").first).to_have_text("6")
    expect(result).to_be_empty()
    save.click()
    page.wait_for_url("**/playlist/*")
    expect(page).to_have_title(re.compile("Hemisphere"))


@pytest.mark.parametrize("trim", [True, False], ids=["rejected", "saved"])
def test_late_save_reply_cannot_change_the_canvas_after_reset(page, cluster_library, trim):
    page.set_viewport_size({"width": 1440, "height": 1050})
    page.goto(f"{cluster_library}/clusters")
    _add(page, ARTISTS[0], "artist")
    bar = page.locator(".cluster-savebar")
    name = bar.locator('input[name="name"]')
    name.fill("Orchestra")
    if trim:
        page.get_by_role("button", name="Trim").click()
        expect(bar.locator(".cluster-mode strong").first).to_have_text("0")

    pending = []
    page.route("**/clusters/save", lambda route: pending.append(route), times=1)
    save = bar.get_by_role("button", name="Save playlist")
    with page.expect_request("**/clusters/save"):
        save.click()
    route, = pending
    response = route.fetch()
    assert response.ok
    assert (response.headers.get("hx-trigger") == "cluster-saved") == (not trim)
    page.get_by_role("button", name="Reset", exact=True).click()
    _add(page, ARTISTS[1], "artist")
    name.fill("Hemisphere")
    page.get_by_title("Fit / recenter").click()
    expect(bar.locator(".cluster-mode strong").first).to_have_text("6")
    route.fulfill(response=response)
    expect(save).to_be_enabled()
    expect(page.locator("#cluster-save-result")).to_be_empty()
    expect(name).to_have_value("Hemisphere")
    expect(page.locator(".cluster-center .cn-seed")).to_have_text(ARTISTS[1])
    save.click()
    page.wait_for_url("**/playlist/*")
    expect(page).to_have_title(re.compile("Hemisphere"))


def test_leaving_restored_track_menu_closes_without_errors(page, cluster_library):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 1440, "height": 1050})
    page.goto(f"{cluster_library}/clusters")
    _add(page, ARTISTS[0], "artist")
    page.get_by_role("button", name="Trim").click()
    count = page.locator(".cluster-mode strong").first
    expect(count).to_have_text("0")
    page.get_by_title("Fit / recenter").click()
    # Pick the top song once the graph and its animated camera have settled.
    page.wait_for_function(f"!{DATA}._autofit")
    point = page.evaluate(f"""async () => {{
        const app = {DATA};
        const song = app.nodes.filter(n => n.state === 'pruned').sort((a, b) => a.y - b.y)[0];
        const project = () => app._fg.graph2ScreenCoords(song.x, song.y);
        let before, after = project();
        do {{
            before = after;
            await new Promise(requestAnimationFrame);
            after = project();
        }} while (before.x !== after.x || before.y !== after.y);
        const canvas = document.querySelector('.cluster-graph canvas').getBoundingClientRect();
        return {{x: canvas.left + after.x, y: canvas.top + after.y}};
    }}""")
    page.mouse.move(point["x"], point["y"])
    page.get_by_title("Restore this track").click()
    expect(count).to_have_text("1")
    expect(page.locator(".cluster-actions .play")).to_be_visible()
    page.mouse.move(10, 10)
    expect(page.locator(".cluster-actions")).to_be_hidden()
    expect(count).to_have_text("1")
    assert not errors


def test_cluster_save_opens_playlist_without_a_generation_window(page, cluster_library):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{cluster_library}/clusters")
    _add(page, ARTISTS[0], "artist")
    bar = page.locator(".cluster-savebar")
    bar.locator('input[name="name"]').fill("Orchestra")
    assert page.evaluate("typeof window.genComplete") == "undefined"
    page.evaluate("""window.addEventListener('app-page-changed', () => {
        window.playlistOpened = true;
    }, {once: true})""")
    with page.expect_response("**/clusters/save") as saved:
        bar.get_by_role("button", name="Save playlist").click()
    assert saved.value.ok
    page.wait_for_url("**/playlist/*")
    expect(page).to_have_title(re.compile("Orchestra"))
    page.wait_for_function("window.playlistOpened")
    assert not errors


def test_seed_songs_wrapping_and_restore(page, cluster_library, action_evidence, store):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 1440, "height": 1050})
    page.goto(cluster_library)
    page.get_by_role('button', name='Explore my festival', exact=True).click()
    cluster_link = page.locator('#app-navigation-menu a[href="/clusters"]')
    expect(cluster_link).to_be_visible()
    cluster_link.click()
    expect(page.locator(".cluster-graph canvas")).to_have_count(1)
    _add(page, ARTISTS[0], "artist")
    name = page.locator('.cluster-savebar input[name="name"]')
    expect(name).to_have_value(ARTISTS[0] + " cluster")
    assert page.evaluate(f"{DATA}.nodes.filter(n => n.kind === 'track').every(n => n.sub === {ARTISTS[:1]!r}[0])")
    page.locator(".cluster-center").get_by_role("button", name="Edit seeds").click()
    expect(page.get_by_role("region", name="Edit central cluster")).to_be_visible()
    expect(page.get_by_role("textbox", name="Add artists, playlists, or songs to the central cluster")).to_be_focused()
    _add(page, ARTISTS[1], "artist")
    expect(name).to_have_value(" + ".join(ARTISTS) + " cluster")
    artists = page.evaluate(f"{DATA}.nodes.filter(n => n.kind === 'track').map(n => n.sub)")
    assert artists.count(ARTISTS[0]) == 3 and artists.count(ARTISTS[1]) == 3
    _add(page, SONG, "song")
    seed_identity = f"JSON.parse(JSON.stringify({DATA}.centralSeeds().map(({{kind, label, keys, recordingId}}) => ({{kind, label, keys, recordingId}}))))"
    seeds = page.evaluate(seed_identity)
    assert seeds[-1] == {
        'kind': 'song', 'label': SONG, 'keys': [identity_key(SONG, ARTISTS[0])],
        'recordingId': store.conn.execute(
            "SELECT recording_id FROM track_sources WHERE video_id='v0-0'").fetchone()[0]}
    expected_name = " + ".join(ARTISTS + [SONG]) + " cluster"
    expect(name).to_have_value(expected_name)
    center = page.locator(".cluster-center")
    expect(center.locator(".cn-seed")).to_have_count(3)
    assert page.evaluate(f"{DATA}.nodes.filter(n => n.kind === 'track').every(n => n.label !== {SONG!r})")
    page.get_by_role("region", name="Edit central cluster").get_by_role("button", name="Done").click()
    saved_seed = page.evaluate(f"{DATA}.randomSeed")
    import time

    page.wait_for_function(f"!{DATA}._autofit && {DATA}._fg.zoom() <= 1.21")
    # Wait for the 400ms fit animation to stop moving before persisting its settled zoom.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        stable = page.evaluate(f"""async () => {{
            const before = {DATA}._fg.zoom();
            for (let i = 0; i < 3; i++) await new Promise(requestAnimationFrame);
            return Math.abs({DATA}._fg.zoom() - before) < 1e-6;
        }}""")
        if stable:
            break
        page.wait_for_timeout(20)
    saved_zoom = page.evaluate(f"{DATA}._fg.zoom()")
    page.evaluate(f"{DATA}.persist(); {DATA}._flushState()")
    page.reload()
    expect(page.locator(".cluster-center .cn-seed")).to_have_count(3)
    expect(name).to_have_value(expected_name)
    assert page.evaluate(seed_identity) == seeds
    assert page.evaluate(f"{DATA}.randomSeed") == saved_seed
    page.wait_for_function(f"{DATA}._pendingView == null", timeout=5000)
    restored = page.evaluate(f"({{zoom: {DATA}._fg.zoom(), view: JSON.parse(localStorage.getItem(ClusterCanvases.key({DATA}.activeId))).view}})")
    assert abs(restored["zoom"] - saved_zoom) < 0.01, (saved_zoom, restored)
    for width in (1440, 1920):
        page.set_viewport_size({"width": width, "height": 1050})
        assert center.evaluate("el => el.scrollWidth <= el.clientWidth")
        assert center.locator(".cn-seeds").evaluate("el => el.scrollWidth <= el.clientWidth")
        assert center.evaluate("el => el.offsetHeight > 140")
        assert center.locator(".cn-seed").last.evaluate("el => el.offsetHeight > 30")
        bounds = center.bounding_box()
        assert 0 <= bounds["x"] and bounds["x"] + bounds["width"] <= width
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        capture(page, path=f'build/test-reports/home-discovery-browser/clusters-{width}.png')
    check_canvas_recolor(page.locator('.cluster-graph canvas'), '--graph-node')
    page.go_back()
    expect(page.locator('.cluster-graph')).to_have_count(0)
    page.go_forward()
    expect(page.locator('.cluster-graph canvas')).to_have_count(1)
    expect(page.locator('.cluster-center .cn-seed')).to_have_count(3)
    assert page.evaluate(seed_identity) == seeds
    check_canvas_recolor(page.locator('.cluster-graph canvas'), '--graph-node')
    assert not errors


def test_removing_an_artist_keeps_developed_branches(page, cluster_library):
    page.set_viewport_size({"width": 1440, "height": 1050})
    page.goto(f"{cluster_library}/clusters")
    _add(page, ARTISTS[0], "artist")
    _add(page, ARTISTS[1], "artist")
    branch = page.evaluate(f"""async () => {{
      const c = {DATA}, parent = c.nodes.find(n => n.kind === 'track');
      await c.grow(parent.id);
      const pinned = c.children(parent.id)[0];
      pinned.fx = pinned.x; pinned.fy = pinned.y;
      return {{ id: parent.id, pinned: pinned.key }};
    }}""")
    assert branch["pinned"]
    page.locator(".cluster-center").get_by_role("button", name="Edit seeds").click()
    page.get_by_role("button", name="Remove " + ARTISTS[1], exact=True).click()
    expect(page.locator(".cluster-center")).to_have_attribute("aria-busy", "false")
    expect(page.locator(".cluster-center .cn-seed")).to_have_count(1)
    expect(page.locator('.cluster-savebar input[name="name"]')).to_have_value(ARTISTS[0] + " cluster")
    remaining = page.evaluate(f"{DATA}.nodes.map(n => n.key)")
    assert branch["pinned"] in remaining
    assert page.evaluate(f"{DATA}.nodes.some(n => n.id === {branch['id']})")
    page.get_by_role("region", name="Edit central cluster").get_by_role("button", name="Done").click()
    # A custom title survives subsequent seed changes and reopening the canvas.
    name = page.locator('.cluster-savebar input[name="name"]')
    name.fill("Late night mix")
    _add(page, ARTISTS[1], "artist")
    expect(name).to_have_value("Late night mix")
    page.evaluate(f"{DATA}._flushState()")
    page.reload()
    expect(name).to_have_value("Late night mix")


@pytest.fixture
def curated_canvas(page, cluster_library, action_evidence):
    page.add_init_script(f"""window.canvasShape = saved => {{
      const c = {DATA};
      const s = saved ? JSON.parse(localStorage.getItem(ClusterCanvases.key(c.activeId))) : c._stateBlob();
      return {{nodes: s.nodes.map(n => ({{id: n.id, parentId: n.parentId, key: n.key,
          state: n.state,
          // Optional seed fields have the same meaning before and after JSON storage.
          seeds: n.seeds && JSON.parse(JSON.stringify(n.seeds)),
          pinned: n._userPinned ? [n.fx, n.fy] : null}})),
        nextId: s.nextId, rootId: s.rootId, trunk: s.trunk, boosted: s.boosted,
        subHues: s.subHues, allowedFamilies: s.allowedFamilies, playlistName: s.playlistName}};
    }};""")
    page.goto(f"{cluster_library}/clusters")
    expect(page.locator(".cluster-graph canvas")).to_have_count(1)
    page.evaluate(f"""() => {{
      const c = {DATA};
      const track = (id, parentId, extra = {{}}) => ({{id, parentId, kind: 'track',
        key: 'key' + id, label: 'Song ' + id, sub: 'Artist', recordingId: id,
        depth: parentId === 1 ? 1 : 2, state: 'neutral', x: id * 100, y: 0, ...extra}});
      c._applyState({{v: 1, nextId: 9, rootId: 1, playlistName: 'Curated canvas',
        randomSeed: 42, allowedFamilies: ['Techno'], boosted: ['key5'], trunk: [2, 3, 7],
        nodes: [{{id: 1, parentId: null, kind: 'central', state: 'central', depth: 0,
          x: 0, y: 0, fx: 0, fy: 0, keys: ['seedA', 'seedB'],
          seeds: [{{kind: 'artist', label: 'A', keys: ['seedA']}},
                  {{kind: 'artist', label: 'B', keys: ['seedB']}}]}},
          track(2, 1), track(3, 1), track(4, 1, {{state: 'pruned'}}),
          track(5, 1), track(6, 1, {{fx: 600, fy: 0, _userPinned: true}}),
          track(7, 2), track(8, 2, {{state: 'pruned'}})]}});
      window.changeSeeds = action => action === 'add'
        ? c.addSeed({{kind: 'artist', label: 'C', keys: ['seedC']}}) : c.removeSeed(1);
    }}""")
    page.wait_for_function(f"{DATA}.nodes.filter(n => n.kind === 'track' && !n._userPinned).every(n => n.fx == null)")
    page.evaluate(f"{DATA}.persist(); {DATA}._flushState()")


@pytest.mark.parametrize("action,failure,fail_at", [
    ("add", "http", 1),
])
def test_refinement_failure_preserves_canvas_and_allows_retry(page, curated_canvas, action, failure, fail_at):
    errors, requests = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    before = page.evaluate("canvasShape(false)")
    assert page.evaluate("canvasShape(true)") == before

    def respond(route):
        requests.append(route.request.post_data_json)
        if len(requests) != fail_at:
            route.fulfill(json={"ring": [{"key": f"new{len(requests)}", "title": "New song",
                                          "artist": "New artist", "recording_id": 100}]})
        elif failure == "network":
            route.abort()
        elif failure == "http":
            route.fulfill(status=503, json={"ring": []})
        elif failure == "json":
            route.fulfill(content_type="application/json", body="{invalid")
        elif failure == "missing":
            route.fulfill(json={})
        else:
            route.fulfill(json={"ring": [{"title": "No identity"}]})

    page.route("**/clusters/expand", respond)
    page.evaluate("action => changeSeeds(action)", action)
    expect(page.locator(".cluster-error")).to_contain_text("Try again")
    expect(page.locator(".cluster-center")).to_have_attribute("aria-busy", "false")
    assert len(requests) == fail_at
    assert page.evaluate("canvasShape(false)") == before
    page.evaluate(f"{DATA}._flushState()")
    assert page.evaluate("canvasShape(true)") == before
    assert page.evaluate(f"{DATA}.exhaustedIds") == []

    # The next attempt succeeds for every parent; the original pins, prunes and boosts survive.
    page.get_by_role("button", name="Try again", exact=True).click()
    expect(page.locator(".cluster-center")).to_have_attribute("aria-busy", "false")
    expect(page.locator(".cluster-error")).not_to_be_visible()
    shape = page.evaluate("canvasShape(false)")
    root = next(n for n in shape["nodes"] if n["id"] == 1)
    assert len(root["seeds"]) == (3 if action == "add" else 1)
    for kept in (2, 4, 5, 6, 8):
        assert next(n for n in shape["nodes"] if n["id"] == kept) == next(
            n for n in before["nodes"] if n["id"] == kept)
    assert shape["boosted"] == ["key5"]
    assert shape["trunk"] == [2]
    assert len(requests) == fail_at + 2
    assert not errors


@pytest.mark.parametrize("action", ["add"])
def test_refinement_accepts_authoritative_empty_rings(page, curated_canvas, action):
    page.set_viewport_size({"width": 1440, "height": 1050})
    before = page.evaluate("canvasShape(false)")
    active_id = page.evaluate(f"{DATA}.activeId")
    page.route("**/clusters/expand", lambda route: route.fulfill(json={"ring": []}))
    page.evaluate("action => changeSeeds(action)", action)
    expect(page.locator(".cluster-error")).not_to_be_visible()
    shape = page.evaluate("canvasShape(false)")
    assert [n["id"] for n in shape["nodes"]] == [1, 2, 4, 5, 6, 8]
    assert shape["nodes"][0]["seeds"] == [
        {"kind": "artist", "label": label, "keys": ["seed" + label]}
        for label in ("A", "B", "C")]
    for kept in shape["nodes"][1:]:
        assert kept == next(n for n in before["nodes"] if n["id"] == kept["id"])
    for field in ("boosted", "allowedFamilies", "playlistName"):
        assert shape[field] == before[field]
    assert shape["trunk"] == [2]
    page.evaluate(f"{DATA}._flushState()")
    assert page.evaluate("canvasShape(true)") == shape
    page.reload()
    expect(page.locator(".cluster-center .cn-seed")).to_have_text(["A", "B", "C"])
    expect(page.locator('.cluster-savebar input[name="name"]')).to_have_value("Curated canvas")
    assert page.evaluate(f"{DATA}.activeId") == active_id
    assert page.evaluate("canvasShape(false)") == shape
    assert page.evaluate("canvasShape(true)") == shape


def test_refinement_does_not_overwrite_curation_during_fetch(page, curated_canvas):
    # A real edit during the request invalidates the draft and remains in the saved canvas.
    page.route("**/clusters/expand", lambda route: route.fulfill(json={"ring": []}))
    page.evaluate(f"""async () => {{
      const c = {DATA}, pending = c.addSeed({{kind: 'artist', label: 'C', keys: ['seedC']}});
      c.prune(5);
      await pending;
      c._flushState();
    }}""")
    expect(page.locator(".cluster-error")).not_to_be_visible()
    shape = page.evaluate("canvasShape(false)")
    assert next(n for n in shape["nodes"] if n["id"] == 5)["state"] == "pruned"
    assert len(shape["nodes"][0]["seeds"]) == 2
    assert page.evaluate("canvasShape(true)") == shape


def test_failed_growth_is_not_recommendation_exhaustion(page, curated_canvas):
    before = page.evaluate("canvasShape(false)")
    page.route("**/clusters/expand", lambda route: route.fulfill(status=500, json={"ring": []}))
    page.evaluate(f"{DATA}.grow(1)")
    expect(page.locator(".cluster-error")).to_be_visible()
    assert page.evaluate(f"{DATA}.exhaustedIds") == []
    assert page.evaluate("canvasShape(false)") == before
    page.route("**/clusters/expand", lambda route: route.fulfill(json={"ring": []}))
    page.get_by_role("button", name="Try again", exact=True).click()
    expect(page.locator(".cluster-error")).not_to_be_visible()
    assert page.evaluate(f"{DATA}.exhaustedIds") == [1]


def test_genre_family_displays_full_name_and_keeps_filter_key(page, cluster_library):
    requests = []
    page.route('**/clusters/genres', lambda route: route.fulfill(json={
        'families': [{'family': 'electro-synth', 'n': 8}], 'genres': []}))

    def expand(route):
        requests.append(route.request.post_data_json)
        route.fulfill(json={'ring': []})

    page.route('**/clusters/expand', expand)
    page.goto(f'{cluster_library}/clusters')
    expect(page.locator('.cluster-graph canvas')).to_have_count(1)
    page.locator('.cluster-genres input').fill('Electronic')
    page.locator('.cg-suggest li').filter(has_text='Electronic & Synth').click()
    expect(page.locator('.cluster-center .cn-seed')).to_have_text('Electronic & Synth')
    expect(page.locator('.cg-chip')).to_have_text('Electronic & Synth')
    expect(page.locator('.cluster-savebar input[name="name"]')).to_have_value('Electronic & Synth cluster')
    assert requests[0]['allow_genres'] == ['electro-synth']
    assert 'electro-synth' not in page.locator('.cluster-page').inner_text().lower()


@pytest.mark.parametrize("kind", ["artist"])
def test_failed_first_seed_does_not_save_an_incomplete_canvas(page, cluster_library, kind):
    page.goto(f"{cluster_library}/clusters")
    expect(page.locator(".cluster-graph canvas")).to_have_count(1)
    page.route("**/clusters/expand", lambda route: route.abort())
    page.evaluate(f"""kind => {{
      const c = {DATA};
      if (kind === 'genre') c.pickFamily('Techno');
      else c.addSeed({{kind: 'artist', label: 'A', keys: ['seedA']}});
    }}""", kind)
    expect(page.locator(".cluster-error")).to_be_visible()
    assert page.evaluate(f"{DATA}.nodes") == []
    assert page.evaluate(f"{DATA}.allowedFamilies") == []
    assert not page.evaluate("Object.keys(localStorage).some(key => key.startsWith('tc:canvas:'))")
    page.route("**/clusters/expand", lambda route: route.fulfill(json={"ring": []}))
    page.get_by_role("button", name="Try again", exact=True).click()
    expect(page.locator(".cluster-center .cn-seed")).to_have_count(1)
    expect(page.locator(".cluster-error")).not_to_be_visible()
    assert page.evaluate(f"{DATA}.centralSeeds()[0].kind") == kind


def test_refinement_does_not_overwrite_a_new_canvas(page, curated_canvas):
    pending = []
    page.route("**/clusters/expand", lambda route: pending.append(route))
    before = page.evaluate("canvasShape(true)")
    with page.expect_request("**/clusters/expand"):
        page.evaluate("() => { window.pendingRefinement = changeSeeds('add'); }")
    old_id = page.evaluate(f"{DATA}.activeId")
    page.evaluate(f"{DATA}.newCanvas()")
    pending[0].fulfill(json={"ring": []})
    page.evaluate("pendingRefinement")
    assert page.evaluate(f"{DATA}.nodes") == []
    assert page.evaluate(f"{DATA}.activeId") != old_id
    expect(page.locator(".cluster-error")).not_to_be_visible()
    assert page.evaluate(f"{DATA}.seedBusy") is False
    # Switching canvases flushes the old, usable canvas before leaving it.
    saved = page.evaluate("id => JSON.parse(localStorage.getItem('tc:canvas:' + id))", old_id)
    assert len(saved["nodes"]) == len(before["nodes"])
    assert saved["trunk"] == before["trunk"]


@pytest.mark.parametrize("change", ["replace"])
@pytest.mark.parametrize("failure", [False])
def test_growth_discards_stale_success_and_failure(page, curated_canvas, change, failure):
    pending = []
    page.route("**/clusters/expand", lambda route: pending.append(route))
    with page.expect_request("**/clusters/expand"):
        page.evaluate(f"() => {{ window.pendingGrowth = {DATA}.grow(2); }}")
    page.evaluate(f"""change => {{
      const c = {DATA}, oldId = c.activeId, state = c._stateBlob();
      if (change === 'prune') c.prune(2);
      else {{
        c.newCanvas();
        if (change === 'roundtrip') c.switchCanvas(oldId);
        else c._applyState(state); // A different canvas reuses the same numeric node IDs.
      }}
      c.clusterError = 'Current error';
      c.retryAction = {{type: 'grow', nodeId: 5}};
    }}""", change)
    before = page.evaluate("canvasShape(false)")
    pending[0].fulfill(status=503 if failure else 200, json={"ring": [
        {"key": "late", "title": "Late response", "artist": "Artist", "recording_id": 101}]})
    page.evaluate("pendingGrowth")
    assert page.evaluate("canvasShape(false)") == before
    assert page.evaluate(f"{DATA}.clusterError") == "Current error"
    assert page.evaluate(f"{DATA}.retryAction") == {"type": "grow", "nodeId": 5}
    assert page.evaluate(f"{DATA}.exhaustedIds") == []
    page.evaluate(f"{DATA}.persist(); {DATA}._flushState()")
    assert page.evaluate("canvasShape(true)") == before


@pytest.mark.parametrize("change", ["replace"])
def test_deep_link_search_cannot_seed_a_replacement_canvas(page, curated_canvas, change):
    pending, expansions = [], []
    page.route("**/clusters/search?*", lambda route: pending.append(route))

    def expand(route):
        expansions.append(route.request.post_data_json)
        route.fulfill(json={"ring": []})

    page.route("**/clusters/expand", expand)
    with page.expect_request("**/clusters/search?*"):
        page.evaluate(f"""() => {{
          window.pendingDeepLink = {DATA}._deepLink('Old linked artist', null, 1, 'Old link');
        }}""")
    page.evaluate(f"""change => {{
      const c = {DATA};
      const oldId = c.activeId, state = c._stateBlob();
      if (change === 'prune') c.prune(2);
      else {{
        c.newCanvas();
        if (change === 'roundtrip') c.switchCanvas(oldId);
        else if (change === 'replace') c._applyState(state);
      }}
      // The user has searched on the replacement canvas, but has not selected its result.
      c.query = 'Replacement artist';
      c.results = [{{kind: 'artist', label: 'Replacement artist', keys: ['replacement']}}];
      c.clusterError = 'Current error'; c.retryAction = {{type: 'grow', nodeId: 5}};
    }}""", change)
    before = page.evaluate("canvasShape(false)")
    pending[0].fulfill(json=[{"kind": "artist", "label": "Old linked artist", "keys": ["old"]}])
    page.evaluate("pendingDeepLink")
    assert page.evaluate("canvasShape(false)") == before
    assert expansions == []
    assert page.evaluate(f"{DATA}.query") == 'Replacement artist'
    assert page.evaluate(f"{DATA}.results[0].label") == 'Replacement artist'
    assert page.evaluate(f"{DATA}.clusterError") == 'Current error'
    assert page.evaluate(f"{DATA}.retryAction") == {"type": "grow", "nodeId": 5}
    if change != "empty":
        page.evaluate(f"{DATA}.persist(); {DATA}._flushState()")
        assert page.evaluate("canvasShape(true)") == before


@pytest.mark.parametrize("phase", ["seed"])
@pytest.mark.parametrize("change", ["replace"])
def test_deep_link_stops_after_stale_seed_or_growth(page, curated_canvas, phase, change):
    pending, expansions = [], []
    page.route("**/clusters/search?*", lambda route: route.fulfill(json=[
        {"kind": "artist", "label": "Linked artist", "keys": ["seed"]}]))

    def expand(route):
        expansions.append(route.request.post_data_json)
        if phase == "seed" or len(expansions) == 2:
            pending.append(route)
        else:
            route.fulfill(json={"ring": [
                {"key": "first", "title": "First song", "artist": "Artist", "recording_id": 102}]})

    page.route("**/clusters/expand", expand)
    with page.expect_request(lambda request: request.url.endswith('/clusters/expand') and (
            phase == 'seed' or 'first' in request.post_data_json['pos_keys'])):
        page.evaluate(f"""() => {{
          const c = {DATA}; window.replacementState = JSON.parse(JSON.stringify(c._stateBlob()));
          c.newCanvas();
          window.pendingDeepLink = c._deepLink('Linked artist', null, 3, 'Linked canvas');
        }}""")
    page.evaluate(f"""change => {{
      const c = {DATA}, oldId = c.activeId;
      c.newCanvas();
      if (change === 'roundtrip') c.switchCanvas(oldId);
      else c._applyState(window.replacementState); // includes IDs reused by the old operation
      c.clusterError = 'Current error'; c.retryAction = {{type: 'grow', nodeId: 5}};
    }}""", change)
    before = page.evaluate("canvasShape(false)")
    assert pending
    count = len(expansions)
    pending[0].fulfill(json={"ring": [
        {"key": "late", "title": "Late song", "artist": "Artist", "recording_id": 103}]})
    page.evaluate("pendingDeepLink")
    assert len(expansions) == count
    assert page.evaluate("canvasShape(false)") == before
    assert page.evaluate(f"{DATA}.clusterError") == 'Current error'
    assert page.evaluate(f"{DATA}.retryAction") == {"type": "grow", "nodeId": 5}
    assert page.evaluate(f"{DATA}.seedBusy") is False
    page.evaluate(f"{DATA}.persist(); {DATA}._flushState()")
    if before["nodes"]:
        assert page.evaluate("canvasShape(true)") == before


def test_deep_link_settle_cannot_change_the_replacement_view(page, curated_canvas):
    page.route("**/clusters/search?*", lambda route: route.fulfill(json=[
        {"kind": "artist", "label": "Linked artist", "keys": ["seed"]}]))
    page.route("**/clusters/expand", lambda route: route.fulfill(json={"ring": []}))
    page.evaluate(f"""() => {{
      const c = {DATA};
      window.replacementState = JSON.parse(JSON.stringify(c._stateBlob()));
      c.newCanvas();
      window.realTimeout = window.setTimeout; window.settles = [];
      window.setTimeout = (fn, ms, ...args) => ms === 700
        ? (window.settles.push(() => fn(...args)), 0) : realTimeout(fn, ms, ...args);
      window.pendingDeepLink = c._deepLink('Linked artist', null, 1, 'Linked canvas');
    }}""")
    page.wait_for_function("window.settles.length === 1")
    page.evaluate(f"""() => {{
      const c = {DATA}; c.newCanvas(); c._applyState(window.replacementState);
      c._autofit = false;
    }}""")
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    page.evaluate(f"""() => {{
      const c = {DATA}; window.viewResets = 0; c.resetView = () => viewResets++;
      window.setTimeout = realTimeout; window.settles.shift()();
    }}""")
    page.evaluate("pendingDeepLink")
    assert page.evaluate("viewResets") == 0


@pytest.mark.parametrize("failure", [False])
def test_shared_state_load_cannot_overwrite_a_replacement_canvas(page, curated_canvas, failure):
    state = page.evaluate(f"{DATA}._stateBlob()")
    pending = []
    page.route("**/clusters/state/SHARED", lambda route: pending.append(route))
    with page.expect_request("**/clusters/state/SHARED"):
        page.evaluate(f"() => {{ window.pendingStateLoad = {DATA}._loadFrom('SHARED'); }}")
    page.evaluate(f"""state => {{
      const c = {DATA}; c.newCanvas(); c._applyState(state);
      c.clusterError = 'Current error'; c.retryAction = {{type: 'grow', nodeId: 5}};
      c.persist(); c._flushState();
      window.beforeState = JSON.stringify(c._stateBlob().nodes.map(n => [n.id, n.key, n.state]));
      window.viewResets = 0; c.resetView = () => viewResets++;
    }}""", state)
    assert pending
    pending[0].fulfill(status=503 if failure else 200, json={**state, "playlistName": "Stale shared name"})
    page.evaluate("pendingStateLoad")
    assert page.evaluate(f"{DATA}.playlistName") == state["playlistName"]
    assert page.evaluate(f"JSON.stringify({DATA}._stateBlob().nodes.map(n => [n.id, n.key, n.state])) === beforeState")
    assert page.evaluate(f"{DATA}.clusterError") == 'Current error'
    assert page.evaluate(f"{DATA}.retryAction") == {"type": "grow", "nodeId": 5}
    assert page.evaluate("viewResets") == 0
    saved = page.evaluate(f"JSON.parse(localStorage.getItem(ClusterCanvases.key({DATA}.activeId)))")
    assert saved["playlistName"] == state["playlistName"]


def _saved_playlist_link(page, store):
    state = page.evaluate(f"{DATA}._stateBlob()")
    state['playlistName'] = 'Saved playlist B'
    state['nodes'][0]['seeds'] = [{'kind': 'artist', 'label': 'Saved B', 'keys': ['saved-b']}]
    iid = store.accounts.get_accounts()[0].id
    pid = store.playlists.upsert_playlist(iid, 'SAVED', 'Saved playlist B', 0, 'h', 1)
    store.playlists.mark_generated_playlist('SAVED')
    store.playlist_recipes.set_recipe('SAVED', {'model': 'cluster'})
    store.playlist_recipes.set_cluster_canvas('SAVED', json.dumps(state))
    return pid


def test_reopening_saved_playlist_keeps_both_local_canvases_after_edit_and_reload(
        page, curated_canvas, cluster_library, store):
    pid = _saved_playlist_link(page, store)
    original_id = page.evaluate(f"{DATA}.activeId")
    page.goto(f'{cluster_library}/playlist/{pid}')
    page.get_by_role('link', name='Open cluster editor', exact=True).click()
    name = page.locator('.cluster-savebar input[name="name"]')
    expect(name).to_have_value('Saved playlist B')
    reopened_id = page.evaluate(f"{DATA}.activeId")
    assert reopened_id != original_id
    assert page.evaluate(f"{DATA}.canvases.length") == 2
    assert page.evaluate('(id) => JSON.parse(localStorage.getItem("tc:canvas:" + id)).playlistName',
                         original_id) == 'Curated canvas'
    name.fill('Edited saved playlist B')
    page.evaluate(f"{DATA}.persist(); {DATA}._flushState()")
    page.reload()
    expect(name).to_have_value('Edited saved playlist B')
    assert page.evaluate(f"{DATA}.activeId") == reopened_id
    page.evaluate(f"id => {DATA}.switchCanvas(id)", original_id)
    expect(name).to_have_value('Curated canvas')
    assert page.evaluate(f"{DATA}.centralSeeds().map(s => s.label)") == ['A', 'B']
    page.evaluate(f"id => {DATA}.switchCanvas(id)", reopened_id)
    expect(name).to_have_value('Edited saved playlist B')
    assert page.evaluate(f"{DATA}.centralSeeds().map(s => s.label)") == ['Saved B']


@pytest.mark.parametrize('failure', ['http'])
def test_failed_saved_playlist_link_preserves_active_local_canvas(
        page, curated_canvas, cluster_library, store, failure):
    pid = _saved_playlist_link(page, store)
    original_id = page.evaluate(f"{DATA}.activeId")
    bad = {'v': 2, 'nodes': []} if failure == 'invalid' else {'v': 1, 'nodes': [None]}
    page.route('**/clusters/state/SAVED', lambda route: route.fulfill(
        status=503 if failure == 'http' else 200, json=bad))
    page.goto(f'{cluster_library}/playlist/{pid}')
    page.get_by_role('link', name='Open cluster editor', exact=True).click()
    expect(page.locator('.cluster-error')).to_contain_text('Could not open the saved cluster.')
    name = page.locator('.cluster-savebar input[name="name"]')
    expect(name).to_have_value('Curated canvas')
    page.evaluate(f"{DATA}.persist(); {DATA}._flushState()")
    assert page.evaluate(f"{DATA}.activeId") == original_id
    assert page.evaluate(f"{DATA}.canvases.length") == 1
    page.reload()
    expect(name).to_have_value('Curated canvas')
    assert page.evaluate(f"{DATA}.centralSeeds().map(s => s.label)") == ['A', 'B']


@pytest.mark.parametrize("expansion", ["success", "failure"])
def test_explore_link_preserves_the_previous_draft_and_its_songs(page, cluster_library, expansion):
    from urllib.parse import urlencode

    page.set_viewport_size({"width": 1440, "height": 1050})
    page.goto(f"{cluster_library}/clusters")
    _add(page, ARTISTS[1], "artist")
    name = page.locator('.cluster-savebar input[name="name"]')
    name.fill("Hemisphere")
    page.wait_for_function("""() => JSON.parse(localStorage.getItem('tc:canvases'))?.some(
        row => row.label === 'Hemisphere')""")
    original = page.evaluate(f"{DATA}.saveKeys()")
    assert len(original) == 6
    page.goto(f"{cluster_library}/")
    params = urlencode({"seed": ARTISTS[0], "depth": 1, "label": "Orchestra"})
    if expansion == "failure":
        page.route("**/clusters/expand", lambda route: route.abort(), times=1)
    page.goto(f"{cluster_library}/clusters?{params}")
    if expansion == "failure":
        expect(page.locator(".cluster-error")).to_be_visible()
        page.reload()
        expect(name).to_have_value("Hemisphere")
        assert page.evaluate(f"{DATA}.saveKeys()") == original
        return
    expect(page.locator(".cluster-center .cn-seed")).to_have_text(ARTISTS[0])
    expect(page.locator(".cluster-mode strong").first).to_have_text("6")
    chips = page.locator(".canvas-chip")
    expect(chips).to_have_text(["Hemisphere", "Orchestra"])
    chips.filter(has_text="Hemisphere").click()
    expect(name).to_have_value("Hemisphere")
    assert page.evaluate(f"{DATA}.saveKeys()") == original
    page.reload()
    expect(name).to_have_value("Hemisphere")
    chips.filter(has_text="Orchestra").click()
    expect(name).to_have_value("Orchestra")
    expect(page.locator(".cluster-center .cn-seed")).to_have_text(ARTISTS[0])


def test_linked_artist_and_genre_seed_together_without_competing_requests(page, cluster_library):
    from urllib.parse import urlencode

    requests = []

    def expand(route):
        requests.append(route.request.post_data_json)
        route.fulfill(json={"ring": []})

    page.route("**/clusters/expand", expand)
    params = urlencode({"seed": ARTISTS[0], "genre": "Techno", "depth": 1, "label": "From Home"})
    page.goto(f"{cluster_library}/clusters?{params}")
    expect(page.locator(".cluster-center .cn-seed")).to_have_text(ARTISTS[0])
    expect(page.locator('.cluster-savebar input[name="name"]')).to_have_value("From Home")
    assert len(requests) == 1
    assert requests[0]["allow_genres"] == ["Techno"]
    assert requests[0]["central_seeds"][0]["kind"] == "artist"
