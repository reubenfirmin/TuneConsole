"""#104/#106: scrolled playlist/album dialogs fit the viewport and keep actions reachable."""
from pathlib import Path

import numpy as np
import pytest
from playwright.sync_api import expect

from yt_playlist.util.matching import identity_key
from tests.prepared_fixture_support import prepared_template
from tests.browser.quiet_action_support import action_evidence  # noqa: F401


@pytest.fixture(scope='session')
def browser_type_launch_args(browser_type_launch_args):
    # Paint scrollbars so dark scrollbar styling in the Similar dialog is rendered and verified.
    return {**browser_type_launch_args, 'ignore_default_args': [
        *browser_type_launch_args.get('ignore_default_args', []), '--hide-scrollbars']}


@pytest.fixture(scope='module')
def similar_catalog_template(_pristine_current_schema):
    def seed(store):
        store.collection.add_saved_album({
            'browse': 'MPRE_layout', 'title': 'Layout release', 'artist': 'Layout artist'})
        tids, vectors = [], []
        for i in range(40):
            title = f'Song {i:02d} ' + 'A long release title with additional details ' * 3 + 'x' * 80
            artist = f'Artist {i:02d} with a long artist credit'
            tids.append(store.tracks.upsert_track(f'layout{i}', title, artist, 'Layout release', 200,
                album_browse_id='MPRE_layout', thumbnail='/static/nag/intro.webp'))
            vectors.append((identity_key(title, artist), np.array([1, i / 100], dtype=np.float32).tobytes()))
        store.rec_model.replace_rec_vectors(vectors)
        store.settings.set_setting('rec_dim', '2')
        return tids

    # Ingestion and vector publication are input to this layout consumer. Keep
    # all forty long rows and retained files, with a private restore per case.
    with prepared_template(_pristine_current_schema, seed) as template:
        yield template


@pytest.fixture
def similar_app(request, store, similar_catalog_template, monkeypatch):
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import album, app_update, audio_vibes, home, playlists, songs, suggest

    # Keep the real pages, menus and similarity endpoint; unrelated application
    # routers have full-app owners such as the TV navigation journey.
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [module.build(ctx)
        for module in (album, app_update, audio_vibes, home, playlists, songs, suggest)])
    similar_catalog_template.restore(store)
    return request.getfixturevalue('live_app')


@pytest.fixture(params=[("playlist", 1280, True), ("album", 1280, False)],
                ids=lambda value: f"{value[0]}-{value[1]}-{'artwork' if value[2] else 'no-artwork'}")
def similar_dialog(similar_app, store, page, request, similar_catalog_template, action_evidence):
    kind, width, artwork = request.param
    playlist = store.playlists.get_playlists()[0]
    browse = "MPRE_layout"
    store.playlists.set_playlist_tracks(playlist.id, similar_catalog_template.result)
    if not artwork:
        with store.conn:
            store.conn.execute('UPDATE track_sources SET thumbnail=NULL')
            from yt_playlist.repos import source_metadata
            source_metadata.refresh_range(store.conn)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": width, "height": 600})
    path = f"/playlist/{playlist.id}" if kind == "playlist" else f"/album?browse={browse}"
    page.goto(similar_app + path)
    # Album and playlist order can differ. Exercise the actual last rendered row.
    trigger = page.get_by_role("button", name="More actions for", exact=False).last
    trigger.scroll_into_view_if_needed()
    # scrollIntoView may return before the page's smooth scroll has advanced.
    # Wait for the actual scrolled state before opening the modal.
    page.wait_for_function("""el => {
        let distance = window.scrollY;
        for (let parent = el.parentElement; parent; parent = parent.parentElement)
            distance = Math.max(distance, parent.scrollTop);
        return distance > 200;
    }""", arg=trigger.element_handle())
    trigger.click()
    page.get_by_role("menuitem", name="Songs like this", exact=True).click()
    dialog = page.locator("#similar-modal .modal-similar")
    expect(dialog).to_be_visible()
    expect(dialog).to_have_css("transform", "none")
    expect(dialog.locator(".alt-row")).to_have_count(12)
    yield dialog, kind, width, artwork
    assert errors == []


def test_similar_results_scroll_without_clipping_actions(similar_dialog, page, request, store, action_evidence):
    dialog, kind, width, artwork = similar_dialog
    bounds = dialog.bounding_box()
    assert bounds is not None
    assert 0 <= bounds["x"] and bounds["x"] + bounds["width"] <= width
    assert 0 <= bounds["y"] and bounds["y"] + bounds["height"] <= 600
    results = dialog.locator("#similar-results")
    rows = results.locator(".alt-row")
    expect(rows).to_have_count(12)
    dimensions = results.evaluate(
        "el => ({w: el.clientWidth, ow: el.offsetWidth, sw: el.scrollWidth, h: el.clientHeight, sh: el.scrollHeight})")
    assert dimensions["sh"] > dimensions["h"], "The fixture must exercise vertical scrolling"
    assert dimensions["sw"] <= dimensions["w"], "Results must not require horizontal scrolling"
    assert dimensions["ow"] - dimensions["w"] <= 10, "Scrollbar must use compact styled width, not native chrome"
    res_box = results.bounding_box()
    assert abs((res_box["x"] + res_box["width"]) - (bounds["x"] + bounds["width"])) <= 2, (
        "Scrollbar must sit flush against the modal's right-hand edge")
    expect(rows.get_by_role("button", name="Play", exact=True)).to_have_count(0)
    close_btn = dialog.locator(".modal-head .song-dialog-close")
    expect(close_btn).to_be_visible()
    expect(close_btn).to_have_attribute("aria-label", "Close")
    expect(dialog.locator(".modal-actions").get_by_role("button", name="Close", exact=True)).to_have_count(0)
    close_box = close_btn.bounding_box()
    assert close_box["y"] < res_box["y"] and close_box["x"] > bounds["x"] + bounds["width"] / 2
    first_play_btn = rows.first.locator("button.pl-play")
    rows.first.locator(".entity-thumbnail").hover()
    expect(first_play_btn).to_be_in_viewport(ratio=1)
    expect(first_play_btn).to_have_css("opacity", "1")
    page.route('**/api/music/play', lambda route: route.fulfill(json={'status': 'playing'}))
    first_index = int(rows.first.locator('.alt-title').inner_text().split()[1])
    with page.expect_request('**/api/music/play') as first_play:
        first_play_btn.click()
    assert first_play.value.post_data_json == {
        'kind': 'track', 'id': store.tracks.recording_for_source(f'layout{first_index}')}
    expect(dialog).to_be_visible()
    if kind == "playlist":
        expect(dialog.get_by_role("button", name="Add to playlist", exact=True)).to_be_in_viewport()
        checkbox = rows.first.get_by_role("checkbox")
        checkbox.check()
        expect(checkbox).to_be_checked()
    output = Path(request.config.getoption('output'))
    page.screenshot(path=output / f'similar-{kind}-{artwork}-first.png')
    results.evaluate("el => el.scrollTop = el.scrollHeight")
    last_play_btn = rows.last.locator("button.pl-play")
    rows.last.locator(".entity-thumbnail").hover()
    expect(last_play_btn).to_be_in_viewport(ratio=1)
    images = rows.locator("img")
    expect(images).to_have_count(12 if artwork else 0)
    if artwork:
        page.wait_for_function("""() => [...document.querySelectorAll('#similar-results img')]
            .every(img => img.complete && img.naturalWidth > 0)""")
        # The real error handler removes failed artwork; actions must still fit after it disappears.
        images.evaluate_all("imgs => imgs.forEach(img => img.dispatchEvent(new Event('error')))")
        expect(images).to_have_count(0)
        dimensions = results.evaluate("el => ({w: el.clientWidth, sw: el.scrollWidth})")
        assert dimensions["sw"] <= dimensions["w"]
        results.evaluate("el => el.scrollTop = 0")
        expect(first_play_btn).to_be_in_viewport(ratio=1)
        results.evaluate("el => el.scrollTop = el.scrollHeight")
        expect(last_play_btn).to_be_in_viewport(ratio=1)
    page.screenshot(path=output / f'similar-{kind}-{artwork}-last.png')
    last_index = int(rows.last.locator('.alt-title').inner_text().split()[1])
    rows.last.locator(".entity-thumbnail").hover()
    with page.expect_request('**/api/music/play') as last_play:
        last_play_btn.click()
    assert last_play.value.post_data_json == {
        'kind': 'track', 'id': store.tracks.recording_for_source(f'layout{last_index}')}
    expect(dialog).to_be_visible()
    close_btn.click()
    expect(dialog).to_be_hidden()
