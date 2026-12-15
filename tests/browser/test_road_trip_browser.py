"""Live-behavior test for the Road Trip tab: create a recipe through the real form, build it into
the on-screen playlist, curate that playlist (cross a slot out, move a slider), and only then save
it - confirming the resulting playlist is tagged Generated (taste-model quarantine + GC eligibility)
and that nothing reached YouTube before the save."""
import re
import json
import os
from pathlib import Path
import socket
import threading
import time
from urllib.parse import parse_qs
from uuid import uuid4

import pytest
import uvicorn

from tests.live_server import LiveServer
from playwright.sync_api import expect

from tests import road_trip_support as road_trip_rec
from yt_playlist.rec import road_trip_candidates as candidates

_REAL_ARTIST_GENRE = candidates.artist_genre
from yt_playlist.rec.road_trip_axes import canonical_genre
from yt_playlist.web.app import create_app
from yt_playlist.web.routes import road_trip as road_trip_route
from tests.conftest import FakeClient, _track
from tests.test_playlist_mirroring import settle_mirror
from tests.road_trip_support import dispatch_route_workers, route_worker_dispatch
from tests.browser_deadline import JourneyTimeout, browser_diagnostics, supervise_journey
from tests.browser.quiet_action_support import action_evidence, assert_quiet_action

pytestmark = pytest.mark.browser


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture(scope='module')
def road_trip_template(_pristine_current_schema):
    from tests.prepared_fixture_support import prepared_template

    def build(source):
        source.genres.configure_catalog()
        iid = source.accounts.upsert_account("Main", None, True)
        # A handful of songs of your own, not one: your side of the mix is the whole collection, so a
        # one-song library leaves nothing to swap in when a slot is crossed out.
        pid = source.playlists.upsert_playlist(iid, "PL1", "Mix", 6, "h", 1.0)
        mine = [source.tracks.upsert_track(f"v{i}", f"My Song {i}", f"My Artist {i}", "Alb", 200, 1)
                for i in range(6)]
        source.playlists.set_playlist_tracks(pid, mine)
        return iid

    with prepared_template(_pristine_current_schema, build) as template:
        yield template


@pytest.fixture
def live_road_trip_app(monkeypatch, unlocked_home_controls, store, road_trip_template):
    iid = road_trip_template.restore(store)
    # The server runs in this process, so patching the Deezer facts lookup here keeps the build
    # (which enriches every "theirs" candidate) entirely offline.
    monkeypatch.setattr(candidates, "_facts",
                        lambda title, artist: {"popularity": 500, "year": 2015,
                                               "genre": "psychedelic", "duration": 245})
    monkeypatch.setattr(candidates, "artist_genre", lambda s, name: "Psychedelic Rock")
    # Picking an artist auto-fills their GENRE, and a genre input resolves through Last.fm and
    # MusicBrainz to find that genre's top artists. Stub it: without this the build makes real
    # network calls, which is both wrong for a test and slow enough to miss the timeout.
    monkeypatch.setattr(candidates, "genre_artists",
                        lambda store, genre, decade=None, limit=12: ["Tame Impala"])

    client = FakeClient(
        # "artist" is what /road_trip/autocomplete/artists reads for the suggestion label; without
        # it the form's typeahead has nothing to offer and the recipe can't be built through the UI.
        search_results=[{"browseId": "UC1", "artist": "Tame Impala"}],
        # Several of their songs, so the pool has somewhere to reach when a slot is crossed out.
        artists={"UC1": {"songs": {"results": [
            {"videoId": f"vt{i}", "title": f"Their Song {i}",
             "artists": [{"name": "Tame Impala", "id": "UC1"}],
             "album": {"name": "Currents", "id": "MPRE1"}, "duration_seconds": 245}
            for i in range(12)]}}})
    # A successful provider write must be verifiable by reading back every song.
    client._catalog.update({f'v{i}': _track(f'v{i}', f'My Song {i}', f'My Artist {i}')
                            for i in range(6)})
    client._catalog.update({row['videoId']: row for row in client._artists['UC1']['songs']['results']})
    store._road_trip_test_mirror = (iid, client)
    app = create_app(store, lambda: {iid: client}, now_fn=lambda: 1000.0)
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    with LiveServer(server):
        yield f"http://127.0.0.1:{port}", store


def _journey_report(request):
    return Path(os.environ.get('TUNECONSOLE_BROWSER_JOURNEY_REPORT',
        str(Path('build/test-reports/road-trip-diagnostics') / request.node.name)))






@pytest.fixture
def paused_road_trip_builds(monkeypatch):
    workers = []
    dispatch_route_workers(monkeypatch, workers.append)
    yield workers
    for worker in workers:
        worker.release()






@pytest.mark.parametrize('edit', ['slider'])
def test_progress_preserves_queued_and_uncommitted_edits_then_resumes(
        live_road_trip_app, paused_road_trip_builds, page, edit):
    base_url, store = live_road_trip_app
    rid = store.road_trip.save_road_trip_recipe(None, 'Pending edits', 50, [], ['Rock'], 60, 1000)
    page.set_default_timeout(10000)
    pending = []

    def progress(route):
        pending.append((route, route.fetch()))

    page.route('**/road_trip/draft/*/progress', progress)
    page.goto(f'{base_url}/road_trip')
    page.evaluate("""() => {
      window.realTimeout = window.setTimeout; window.queuedSteers = [];
      window.setTimeout = (fn, ms, ...args) => {
        if (ms === 350) {
          queuedSteers.push(() => fn(...args)); return realTimeout(() => {}, 3600000);
        }
        if (ms === 900) return realTimeout(() => {}, 3600000);
        return realTimeout(fn, ms, ...args);
      };
    }""")
    page.locator('.rt-saved-routes summary').click()
    page.locator('.rt-recipe-select').click()
    expect(page.get_by_role('textbox', name='Route name', exact=True)).to_have_value('Pending edits')
    page.locator('.rt-form button.rt-gen-btn').click()
    expect(page.locator('.rt-draft.is-building')).to_be_visible()
    expect(page.locator('.rt-step')).to_have_count(3)
    expect(page.locator('.rt-step[open]')).to_have_count(0)
    expect(page.locator('.rt-draft-head .rt-status')).to_have_text('Building')
    expect(page.locator('.rt-list .rt-row').first).to_be_in_viewport(ratio=1)
    for selector in ('.rt-draft-head', '.rt-building', '.rt-queue-toolbar'):
        expect(page.locator(selector)).to_be_in_viewport(ratio=1)
    assert page.locator('.rt-control-deck').bounding_box()['y'] < page.locator('.rt-draft-head').bounding_box()['y']
    form = page.locator('.rt-form').element_handle()

    def request_progress():
        count = len(pending)
        with page.expect_request(f'**/road_trip/draft/{rid}/progress'):
            page.evaluate("""rid => {
              window.progressFinished = false;
              htmx.ajax('GET', '/road_trip/draft/' + rid + '/progress',
                {target: '#road-trip-body', swap: 'innerHTML'})
                .then(() => { window.progressFinished = true; });
            }""", rid)
        # The request event precedes the route's response body, especially when
        # a current-owner snapshot must be opened. Wait for that exact capture.
        deadline = time.monotonic() + 10
        while len(pending) == count and time.monotonic() < deadline:
            page.wait_for_timeout(10)
        assert len(pending) == count + 1
        return pending[-1]

    def finish_progress(poll, response):
        assert response.status == 200
        poll.fulfill(response=response)
        page.wait_for_function('window.progressFinished')

    poll, old_response = request_progress()
    if edit in ('duration', 'slider'):
        mix = page.locator('.rt-step').filter(has=page.locator('summary strong', has_text='Shape the mix'))
        if not mix.evaluate('el => el.open'):
            mix.locator('summary').click()
    if edit == 'genre':
        page.locator('.rt-step summary').filter(has_text='Passenger music').click()
        page.get_by_role('tab', name='Genres', exact=True).click()
        genre = page.get_by_role('combobox', name='Add a passenger genre', exact=True)
        genre.fill('Funk')
        page.wait_for_function('Array.isArray(window.__genreOpts)')
        # The full taxonomy has more than eight subgenres containing "funk".
        # Its exact match must still be offered inside the bounded suggestion list.
        expect(page.locator('.rt-select-menu:visible .rt-suggestion').first.locator('span')).to_have_text('funk')
        page.locator('.rt-suggestion').get_by_text('funk', exact=True).click()
    elif edit == 'duration':
        page.get_by_role('button', name='30 min', exact=True).click()
    elif edit == 'slider':
        page.locator('#rt-familiarity').evaluate("""el => {
          el.focus(); el.value = '80'; el.dispatchEvent(new Event('input', {bubbles: true}));
        }""")
    else:
        page.get_by_role('button', name='Rename', exact=True).click()
        page.get_by_role('textbox', name='Route name', exact=True).fill('An unfinished new name')
    finish_progress(poll, old_response)
    assert page.evaluate('form => form.isConnected', form)
    assert store.road_trip.get_road_trip_recipe(rid)['name'] == 'Pending edits'

    # A second old poll must also stay obsolete after the save's new editor is mounted.
    stale_poll, stale_response = request_progress()
    if edit == 'name':
        page.get_by_role('button', name='Save name', exact=True).click()
    else:
        if edit == 'slider':
            page.locator('#rt-familiarity').dispatch_event('change')
        # Keep automatic polls paused through the final controlled response.
        # An automatic poll can supersede that response at the shared target.
        page.evaluate("""() => {
          queuedSteers.splice(0).forEach(run => run());
        }""")
    page.wait_for_function('form => !form.isConnected', arg=form)
    saved_form = page.locator('.rt-form').element_handle()
    finish_progress(stale_poll, stale_response)
    assert page.evaluate('form => form.isConnected', saved_form)
    recipe = store.road_trip.get_road_trip_recipe(rid)
    if edit == 'genre':
        assert 'Funk' in {canonical_genre(g) for g in recipe['genres']}
    elif edit == 'duration':
        assert recipe['target_minutes'] == 30
    elif edit == 'slider':
        assert recipe['familiarity_pct'] == 80
    else:
        assert recipe['name'] == 'An unfinished new name'
    # A progress refresh must leave the listener at the controls they reopened.
    page.locator('.rt-step summary').filter(has_text='Passenger music').click()
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    fresh_poll, fresh_response = request_progress()
    finish_progress(fresh_poll, fresh_response)
    assert not page.evaluate('form => form.isConnected', saved_form)
    expect(page.locator('.rt-step[open] summary')).to_contain_text('Passenger music')
    assert page.evaluate('window.scrollY') == 0


def test_immediate_build_reveals_songs_but_failed_rebuild_keeps_editor(live_road_trip_app, page, monkeypatch):
    from yt_playlist.controllers.road_trip_commands import RoadTripCommands

    base_url, store = live_road_trip_app
    # A library-only build can already be complete in the first response.
    monkeypatch.setattr(RoadTripCommands, 'client', lambda self: None)
    store.road_trip.save_road_trip_recipe(None, 'Short trip', 100, [], [], 20, 1000)
    page.goto(f'{base_url}/road_trip')
    page.locator('.rt-saved-routes summary').click()
    page.locator('.rt-recipe-select').click()
    expect(page.get_by_role('textbox', name='Route name', exact=True)).to_have_value('Short trip')
    page.locator('.rt-form button.rt-gen-btn').click()
    expect(page.locator('.rt-draft-head .rt-status')).to_have_text('Ready')
    expect(page.locator('.rt-step[open]')).to_have_count(0)
    expect(page.locator('.rt-row').first).to_be_in_viewport(ratio=1)

    # A failed build can return the previous draft alongside the error.
    monkeypatch.setattr(RoadTripCommands, 'build', lambda self, recipe_id: {'error': 'No tracks found.'})
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    page.locator('.rt-step summary').filter(has_text='Your music').click()
    page.locator('.rt-rebuild-btn').click()
    expect(page.locator('#road-trip-body > .rt-error')).to_be_in_viewport()
    expect(page.locator('.rt-step[open] summary')).to_contain_text('Your music')
    expect(page.locator('.rt-draft-head .rt-status')).to_have_text('Ready')


def test_build_curate_then_save_road_trip_recipe(live_road_trip_app, page, monkeypatch, request):
    report = _journey_report(request)
    with browser_diagnostics(page, report) as checkpoint:
        _build_curate_then_save_road_trip_recipe(live_road_trip_app, page, monkeypatch, checkpoint)


def _build_curate_then_save_road_trip_recipe(live_road_trip_app, page, monkeypatch, road_trip_journey):
    base_url, store = live_road_trip_app
    road_trip_journey('open recipe editor')
    page.goto(f"{base_url}/road_trip")

    page.fill("form input[x-model='name']", "Beach Run")
    page.locator(".rt-duration input").first.fill("0")      # a 20-minute trip, so the pool outlasts
    page.locator(".rt-duration input").last.fill("20")      # the playlist and a swap has somewhere to go
    page.click("button:has-text('Choose passenger music')")
    page.fill("form input[x-model='artistQuery']", "Tame Impala")
    page.wait_for_selector(".rt-suggestion")
    page.click(".rt-suggestion")
    expect(page.get_by_role("slider", name="Tame Impala", exact=True)).to_have_value("50")
    expect(page.get_by_role("slider", name="Psychedelic Rock", exact=True)).to_have_value("100")
    road_trip_journey('build playlist from route form')
    page.click(".rt-form button:has-text('Build playlist')")
    expect(page.locator(".rt-recipe")).to_contain_text("Beach Run")
    expect(page.locator(".rt-draft")).to_be_visible(timeout=10000)
    expect(page.locator(".rt-list .rt-row").first).to_be_visible()
    save_button = page.get_by_role("button", name="Save playlist", exact=True)
    expect(save_button).to_be_visible(timeout=10000)
    expect(save_button.locator("svg")).to_have_count(0)
    expect(page.get_by_role("button", name="Rebuild", exact=True)).to_be_visible()
    assert store.road_trip.list_road_trip_recipes()[0]["last_playlist_id"] is None
    rid = store.road_trip.list_road_trip_recipes()[0]["id"]
    seed = store.road_trip.get_road_trip_draft(rid)['seed']
    expect(page.locator(".rt-step[open]")).to_have_count(0)
    expect(page.locator(".rt-axes .fp-slider").first).to_be_attached()

    # Draft rows keep Swap immediate without the triple-dot song menu.
    road_trip_journey('verify draft track actions')
    track = page.locator(".rt-list .rt-row").first
    expect(track.get_by_title("More actions")).to_have_count(0)
    expect(track.get_by_title("Swap this song")).to_be_visible()

    # Every mix control saves and replaces the editor. Keep the section the user chose open
    # across those swaps, and verify the edits still reach the recipe.
    mix = page.locator(".rt-step").filter(has=page.locator("summary strong", has_text="Shape the mix"))
    passenger = page.locator(".rt-step").filter(has=page.locator("summary strong", has_text="Passenger music"))
    mix.locator("summary").click()
    edits = [
        ("#rt-balance", "ArrowRight", "own_pct", 45),
        ("#rt-familiarity", "ArrowRight", "familiarity_pct", 55),
        ("input[aria-label='hours']", "ArrowUp", "target_minutes", 80),
        ("input[aria-label='minutes']", "ArrowUp", "target_minutes", 85),
        (".rt-preset:has-text('30 min')", None, "target_minutes", 30),
    ]
    for selector, key, field, expected in edits:
        road_trip_journey('replace recipe form after ' + selector)
        old_form = page.locator(".rt-form").element_handle()
        control = page.locator(selector)
        if key:
            control.press(key)
            control.press("Tab")  # commit number-input changes without choosing another section
        else:
            control.click()
        page.wait_for_function("form => !form.isConnected", arg=old_form)
        expect(mix).to_have_js_property("open", True)
        expect(passenger).to_have_js_property("open", False)
        assert store.road_trip.get_road_trip_recipe(rid)[field] == expected
        draft = store.road_trip.get_road_trip_draft(rid)
        assert draft[field] == expected and draft['seed'] == seed

    page.get_by_role("button", name="Choose passenger music").click()
    expect(passenger).to_have_js_property("open", True)
    expect(mix).to_have_js_property("open", False)
    expect(passenger.locator(".rt-axis-context").first).to_contain_text("Tame Impala")

    # Genre and year sliders share the recipe form. Moving one must send its own value,
    # without the hidden sliders in another section overriding it.
    road_trip_journey('pin passenger genre to zero')
    genre_slider = passenger.get_by_role("slider", name="Psychedelic Rock", exact=True)
    old_form = page.locator(".rt-form").element_handle()
    with page.expect_request(f"**/road_trip/draft/{rid}/tilt") as request:
        genre_slider.press("Home")
    posted = parse_qs(request.value.post_data)
    assert posted["share"] == ["0"]
    page.wait_for_function("form => !form.isConnected", arg=old_form)
    expect(genre_slider).to_have_value("0")
    expect(passenger).to_have_js_property("open", True)
    state = store.road_trip.get_road_trip_draft(rid)
    assert state["targets"]["theirs"][posted["axis"][0]] == 0.0
    assert state["targets"]["mine"] == {}
    assert state["stats"]["their_count"] == 0

    # Restoring that slider restores the passenger tracks before continuing to curate the mix.
    old_form = page.locator(".rt-form").element_handle()
    road_trip_journey('restore passenger genre balance')
    genre_slider.press("End")
    page.wait_for_function("form => !form.isConnected", arg=old_form)
    expect(genre_slider).to_have_value("100")
    assert store.road_trip.get_road_trip_draft(rid)["stats"]["their_count"] > 0

    passenger.locator("summary").press("Enter")
    expect(page.locator(".rt-step[open]")).to_have_count(0)
    mix.locator("summary").press("Enter")
    expect(mix).to_have_js_property("open", True)

    # Cross a slot out: the recipe fills it back in rather than leaving a hole. Assert on the row's
    # video id, which expect() retries until the swap lands (a title read races the swap).
    road_trip_journey('swap a draft slot')
    rows = page.locator(".rt-list .rt-row")
    before = rows.count()
    first_vid = rows.first.get_attribute("data-vid")
    expect(page.locator('.rt-loading-screen')).to_be_hidden()
    expect(rows.first.locator('.rt-x')).to_be_visible()
    rows.first.locator(".rt-x").click()
    expect(page.locator('.rt-loading-screen')).to_be_hidden()
    expect(page.locator(".rt-list .rt-row").first).not_to_have_attribute("data-vid", first_vid)
    expect(page.locator(".rt-list .rt-row")).to_have_count(before)
    expect(mix).to_have_js_property("open", True)
    expected_videos = rows.evaluate_all("rows => rows.map(row => row.dataset.vid)")

    saving, release = threading.Event(), threading.Event()
    from yt_playlist.library import recording_playlists
    save_playlist = recording_playlists.save_generated

    def slow_save(*args, **kwargs):
        assert [track['video_id'] for track in args[3]] == expected_videos
        saving.set()
        assert release.wait(15), "test did not release the local save"
        return save_playlist(*args, **kwargs)

    monkeypatch.setattr(recording_playlists, "save_generated", slow_save)
    try:
        road_trip_journey('open loading popup while local save is held')
        with page.expect_popup() as opened:
            page.get_by_role("button", name="Save playlist").click()
        loading = opened.value
        expect(loading).to_have_url(re.compile(r'^blob:' + re.escape(base_url) + '/'))
        expect(loading.get_by_role("heading", name="Wiring up your playlist", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Save playlist")).to_be_disabled()
        assert saving.wait(5), 'The save request did not reach the local write boundary'
        assert store.road_trip.get_road_trip_recipe(rid)["last_playlist_id"] is None
    finally:
        release.set()
    road_trip_journey('finish local save and navigate to Generated playlist')
    page.wait_for_url("**/playlist/*", timeout=10000)
    if not loading.is_closed():
        loading.wait_for_event('close', timeout=5000)
    assert loading.is_closed()

    recipes = store.road_trip.list_road_trip_recipes()
    assert len(recipes) == 1
    reference = recipes[0]["last_playlist_id"]
    assert reference.startswith('playlist:')
    playlist = store.playlists.get_playlist(int(reference.split(':', 1)[1]))
    expect(page).to_have_url(f"{base_url}/playlist/{playlist.id}")
    songs = store.playlists.get_playlist_tracks_with_meta(playlist.id)
    assert [row[1] for row in songs] == expected_videos
    account, client = store._road_trip_test_mirror
    assert settle_mirror(store.youtube, playlist.id, {account: client}) == 'confirmed'
    last_ytm = store.playlists.get_playlist(playlist.id).provider_playlist_id
    assert store.youtube.mirror_state(playlist.id)['device_generated'] == 1
    assert len(client.created) == 1 and client.created[0][:2] == (last_ytm, 'Road Trip: Beach Run #1')
    assert [video for pid, videos in client.added if pid == last_ytm for video in videos] in (
        expected_videos, expected_videos[1:])
    assert [track['videoId'] for track in client.get_playlist(last_ytm, limit=None)['tracks']] == expected_videos
    assert any(row[1].startswith('vt') for row in songs), 'The saved mix must contain passenger music'
    assert all(row[2].strip() and row[3].strip() for row in songs), songs
    assert all((row[2], row[3]) == (f'Their Song {row[1][2:]}', 'Tame Impala')
               for row in songs if row[1].startswith('vt')), songs
    road_trip_journey('verify saved passenger identities and rendered labels')
    for _, _, title, artist, *_ in songs:
        expect(page.get_by_text(title, exact=True).first).to_be_visible()
        expect(page.get_by_text(artist, exact=True).first).to_be_visible()
    page.goto(f'{base_url}/road_trip')
    page.locator('.rt-saved-routes summary').click()
    destination = f'/playlist/{playlist.id}'
    last_saved = page.get_by_role('link', name='Last saved', exact=True)
    expect(last_saved).to_be_visible()
    expect(last_saved).to_have_attribute('href', destination)
    expect(last_saved.locator('svg')).to_have_count(0)
    page.locator('.rt-recipe-select').click()
    expect(page.locator('.rt-step[open]')).to_have_count(0)
    saved = page.get_by_role('link', name='Saved', exact=True)
    expect(saved).to_be_visible()
    expect(saved).to_have_attribute('href', destination)
    expect(saved.locator('svg')).to_have_count(0)


def test_failed_save_closes_loading_screen_and_keeps_the_draft(live_road_trip_app, page, monkeypatch):
    base_url, store = live_road_trip_app
    rid = store.road_trip.save_road_trip_recipe(None, "Save failure", 100, [], [], 20, 1000)
    state = road_trip_rec.start_draft(store, store.road_trip.get_road_trip_recipe(rid), 1000, seed=7)
    road_trip_rec.finish_draft(state, store, 1000)
    state['revision'] = uuid4().hex
    store.road_trip.save_road_trip_draft(rid, state, 1000)
    release = threading.Event()

    def failed_save(*args, **kwargs):
        assert release.wait(15), "test did not release the local save"
        raise RuntimeError("Local save unavailable")

    from yt_playlist.library import recording_playlists
    monkeypatch.setattr(recording_playlists, "save_generated", failed_save)
    page.goto(f"{base_url}/road_trip")
    try:
        with page.expect_popup() as opened:
            page.get_by_role("button", name="Save playlist").click()
        loading = opened.value
        expect(loading.get_by_role("heading", name="Wiring up your playlist", exact=True)).to_be_visible()
    finally:
        release.set()
    expect(page.locator(".gen-done")).to_contain_text("Couldn't save")
    expect(page.get_by_role("button", name="Save playlist")).to_be_enabled()
    if not loading.is_closed():
        loading.wait_for_event("close", timeout=5000)
    assert loading.is_closed()
    expect(page).to_have_url(f"{base_url}/road_trip")
    expect(page.locator(".rt-row")).to_have_count(len(state["picked"]))
    assert store.road_trip.get_road_trip_draft(rid)["saved_playlist_id"] is None


def test_artist_search_distinguishes_same_name_channels(live_road_trip_app, page, monkeypatch):
    base_url, store = live_road_trip_app
    channels = ('UCTwinsNorth', 'UCTwinsSouth')
    store.artists.ensure_artist('Twins', provider='youtube', provider_id=channels[0])
    dispatch_route_workers(monkeypatch, lambda fn: None)
    monkeypatch.setattr(FakeClient, 'search', lambda self, query, filter='songs': [
        {'artist': 'Twins', 'browseId': channel} for channel in channels
    ] if filter == 'artists' and query == 'Twins' else [])

    page.goto(f'{base_url}/road_trip')
    page.get_by_role('textbox', name='Route name').fill('Passenger Twins')
    page.get_by_role('button', name='Choose passenger music').click()
    page.locator('input[x-model=artistQuery]').fill('Twins')
    for channel in channels:
        expect(page.get_by_role('button', name=f'Twins {channel}', exact=True)).to_be_visible()
    page.get_by_role('button', name=f'Twins {channels[1]}', exact=True).click()
    expect(page.get_by_role('button', name='Remove Twins', exact=True)).to_be_visible()

    page.get_by_role('button', name='Build playlist', exact=True).click()
    page.locator('.rt-saved-routes summary').click()
    expect(page.locator('.rt-recipe')).to_have_count(1)
    recipe = store.road_trip.list_road_trip_recipes()[0]
    assert list(recipe['artist_refs'].values()) == [{'name': 'Twins', 'browse_id': channels[1]}]




@pytest.mark.parametrize("addition", ["canonical-artist", "genre"])
def test_adding_passenger_music_updates_sliders_before_tracks_arrive(live_road_trip_app, page, monkeypatch, addition):
    base_url, store = live_road_trip_app
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    genres = ["Rock", "Pop", "Jazz"]
    rid = store.road_trip.save_road_trip_recipe(None, "Add music", 0, [], genres, 100, 1000)
    state = road_trip_rec.start_draft(store, store.road_trip.get_road_trip_recipe(rid), 1000, seed=7)
    state["pool"] = [candidates._candidate(
        f"{genre}-{i}", f"Song {i}", f"Artist {genre} {i}", "", None, 300, "theirs", genre, 1995)
        for genre in genres for i in range(12)]
    for candidate in state["pool"]:
        candidate["score"] = 1
    state["targets"]["theirs"] = {"genre:" + g: p for g, p in zip(genres, [.6, .3, .1])}
    state["done_inputs"] = genres.copy()
    state["own_facts_left"] = 0
    road_trip_rec.finish_draft(state, store, 1000)
    state['revision'] = uuid4().hex
    store.road_trip.save_road_trip_draft(rid, state, 1000)
    held = []
    dispatch_route_workers(monkeypatch, held.append)
    channel = 'UCSelectedJourney'
    artist = (f'@artist:{store.artists.ensure_artist("Journey", provider="youtube", provider_id=channel)}'
              if addition == 'canonical-artist' else 'Journey')
    monkeypatch.setattr(candidates, "artist_genre",
                        lambda store, name: "Classic Rock" if name == artist else None)
    page.route("**/road_trip/autocomplete/artists?*",
               lambda route: route.fulfill(json={"results": [
                   {'key': artist, 'name': 'Journey'} if addition == 'canonical-artist' else artist]}))

    def songs(client, kind, name, cap, store=None, decade=None, *, browse_id=None):
        genre = "Classic Rock" if kind == "artist" else name
        return ([{"video_id": f"new-{name}-{i}", "title": f"New song {i}",
                  "artist": name if kind == "artist" else f"{name} Artist {i}", "album": "",
                  "thumbnail": None, "duration": 300, "genre": genre, "artist_browse_id": browse_id}
                 for i in range(8)], [])

    monkeypatch.setattr(candidates, "other_input_songs", songs)
    page.goto(f"{base_url}/road_trip")
    expect(page.locator(".rt-step[open]")).to_have_count(0)
    passenger = page.locator(".rt-step").filter(has=page.locator("summary strong", has_text="Passenger music"))
    passenger.locator("summary").click()
    new_genre = "Funk" if addition == "genre" else "Classic Rock"
    try:
        old_form = page.locator(".rt-form").element_handle()
        if addition == "genre":
            passenger.get_by_role("tab", name="Genres", exact=True).click()
            passenger.get_by_role("combobox", name="Add a passenger genre").fill("Electronic")
            expect(passenger.locator(".rt-suggestion").get_by_text("Electronic & Synth", exact=True)).to_be_visible()
            passenger.get_by_role("combobox", name="Add a passenger genre").fill("Funk")
            passenger.locator(".rt-suggestion").get_by_text("Funk", exact=True).click()
        else:
            passenger.locator("input[x-model=artistQuery]").fill("Journey")
            passenger.get_by_role("button", name="Journey", exact=True).click()
        expect(page.locator(".rt-loading-screen")).to_be_hidden()
        page.wait_for_function("form => !form.isConnected", arg=old_form)
        assert not errors
        assert held
        waiting = store.road_trip.get_road_trip_draft(rid)
        assert waiting["building"]
        assert not any(c["genre"] == new_genre for c in waiting["pool"])
        assert new_genre in {canonical_genre(g) for g in store.road_trip.get_road_trip_recipe(rid)["genres"]}
        if addition != "genre":
            assert waiting["inputs"]["artists"] == [artist]
            expect(passenger.get_by_role("slider", name="Journey", exact=True)).to_be_visible()
            expect(passenger.get_by_role("button", name="Remove Classic Rock", exact=True)).to_be_visible()
            expect(passenger.locator(".rt-axis-context").filter(has_text="Like Journey")).to_be_visible()
        for genre, pct in zip(genres + [new_genre], [45, 23, 7, 25]):
            slider = passenger.get_by_role("slider", name=genre, exact=True)
            expect(slider).to_be_visible()
            expect(slider).to_be_disabled()
            expect(slider).to_have_value(str(pct))
    finally:
        for worker in held:
            worker()
    expect(passenger.get_by_role("slider", name=new_genre, exact=True)).to_be_enabled(timeout=10000)
    assert any(c["genre"] == new_genre for c in store.road_trip.get_road_trip_draft(rid)["picked"])
    page.reload()
    expect(page.locator(".rt-step[open]")).to_have_count(0)
    passenger.locator("summary").click()
    for genre, pct in zip(genres + [new_genre], [45, 23, 7, 25]):
        expect(passenger.get_by_role("slider", name=genre, exact=True)).to_have_value(str(pct))
    if addition != "genre":
        expect(passenger.get_by_role('button', name='Remove Journey', exact=True)).to_be_visible()
        expect(passenger.get_by_role("slider", name="Journey", exact=True)).to_be_visible()
        expect(passenger.get_by_role("button", name="Remove Classic Rock", exact=True)).to_be_visible()
        expect(passenger.locator(".rt-axis-context").filter(has_text="Like Journey")).to_be_visible()




def test_saved_overallocated_passenger_balance_is_normalized(live_road_trip_app, page, monkeypatch):
    base_url, store = live_road_trip_app
    genres = ["Post-Punk", "Singer-Songwriter", "Indie Rock", "Alternative Rock"]
    rid = store.road_trip.save_road_trip_recipe(None, "Saved balance", 0, [], genres, 60, 1000)
    state = road_trip_rec.start_draft(store, store.road_trip.get_road_trip_recipe(rid), 1000, seed=1)
    state["pool"] = [candidates._candidate(
        f"track-{i}", f"Song {i}", f"Artist {i}", "", None, 300, "theirs", genre, 1995)
        for i, genre in enumerate(genres)]
    for candidate in state["pool"]:
        candidate["score"] = 1
    state["own_facts_left"] = 0
    road_trip_rec.finish_draft(state, store, 1000)
    # The saved values from the reported draft total 213%, before a slider is even touched.
    state["targets"]["theirs"] = {f"genre:{g}": p for g, p in zip(genres, [1, .25, .53, .35])}
    for row in state["axes"]["theirs"]:
        row["target"] = state["targets"]["theirs"].get(row["key"])
    state['revision'] = uuid4().hex
    store.road_trip.save_road_trip_draft(rid, state, 1000)
    held = []
    dispatch_route_workers(monkeypatch, held.append)
    page.goto(f"{base_url}/road_trip")
    expect(page.locator(".rt-step[open]")).to_have_count(0)
    passenger = page.locator(".rt-step").filter(has=page.locator("summary strong", has_text="Passenger music"))
    passenger.locator("summary").click()
    for genre, pct in zip(genres, [47, 12, 25, 16]):
        expect(passenger.get_by_role("slider", name=genre, exact=True)).to_have_value(str(pct))

    try:
        old_form = page.locator(".rt-form").element_handle()
        passenger.get_by_role("slider", name="Post-Punk", exact=True).press("End")
        page.wait_for_function("form => !form.isConnected", arg=old_form)
        for genre, pct in zip(genres, [100, 0, 0, 0]):
            expect(passenger.get_by_role("slider", name=genre, exact=True)).to_have_value(str(pct))
        assert sum(store.road_trip.get_road_trip_draft(rid)["targets"]["theirs"].values()) == 1
    finally:
        for worker in held:
            worker()

    expect(passenger.get_by_role("slider", name="Post-Punk", exact=True)).to_be_enabled(timeout=10000)
    # A background enrichment can discover another genre after the targets were set. Its observed
    # share must not be added on top of the existing 100% requested budget on the next render.
    saved = store.road_trip.get_road_trip_draft(rid)
    saved["axes"]["theirs"].append({"key": "genre:Funk", "kind": "genre", "name": "Funk",
                                     "share": .4, "target": None})
    store.road_trip.save_road_trip_draft(rid, saved, 1000)
    page.reload()
    expect(page.locator(".rt-step[open]")).to_have_count(0)
    passenger.locator("summary").click()
    for genre, pct in zip(genres + ["Funk"], [100, 0, 0, 0, 0]):
        expect(passenger.get_by_role("slider", name=genre, exact=True)).to_have_value(str(pct))


def test_opening_road_trip_with_existing_draft_renders_immediately_without_stuck_loader(
        live_road_trip_app, page):
    base_url, store = live_road_trip_app
    rid = store.road_trip.save_road_trip_recipe(None, "Existing Draft", 100, [], [], 20, 1000)
    state = road_trip_rec.start_draft(store, store.road_trip.get_road_trip_recipe(rid), 1000, seed=1)
    road_trip_rec.finish_draft(state, store, 1000)
    state['revision'] = uuid4().hex
    store.road_trip.save_road_trip_draft(rid, state, 1000)

    # Direct load with a pre-existing draft renders immediately without a stuck overlay.
    page.goto(f'{base_url}/road_trip')
    expect(page.locator('.rt-draft-head')).to_be_visible()
    expect(page.locator('.rt-list .rt-row').first).to_be_visible()
    expect(page.locator('.rt-loading-screen')).to_be_hidden()

    # In-app SPA navigation from another tab also renders the existing draft cleanly.
    page.goto(f'{base_url}/playlists')
    page.locator('nav a[href="/road_trip"]').click()
    expect(page.locator('.rt-draft-head')).to_be_visible()
    expect(page.locator('.rt-list .rt-row').first).to_be_visible()
    expect(page.locator('.rt-loading-screen')).to_be_hidden()


def test_selecting_unowned_artist_shows_thumbnail_updates_balance_without_card_progress(
        live_road_trip_app, page, monkeypatch):
    base_url, store = live_road_trip_app
    candidates._ARTIST_GENRE_CACHE.clear()
    try:
        genres = ["Rock", "Pop", "Jazz"]
        rid = store.road_trip.save_road_trip_recipe(None, "Sasha Trip", 0, [], genres, 100, 1000)
        state = road_trip_rec.start_draft(store, store.road_trip.get_road_trip_recipe(rid), 1000, seed=7)
        state["pool"] = [candidates._candidate(
            f"{genre}-{i}", f"Song {i}", f"Artist {genre} {i}", "", None, 300, "theirs", genre, 1995)
            for genre in genres for i in range(12)]
        for candidate in state["pool"]:
            candidate["score"] = 1
        state["targets"]["theirs"] = {"genre:" + g: p for g, p in zip(genres, [.6, .3, .1])}
        state["done_inputs"] = genres.copy()
        state["own_facts_left"] = 0
        road_trip_rec.finish_draft(state, store, 1000)
        state['revision'] = uuid4().hex
        store.road_trip.save_road_trip_draft(rid, state, 1000)
        held = []
        dispatch_route_workers(monkeypatch, held.append)

        # Restore the real artist_genre so @youtube-artist resolves via display name + Last.fm.
        monkeypatch.setattr(candidates, "artist_genre", _REAL_ARTIST_GENRE)
        monkeypatch.setattr(candidates.lastfm, "api_key", lambda s: "test-key")
        monkeypatch.setattr(candidates.lastfm, "artist_genre",
                            lambda artist, key, matcher=None: "Electronic" if artist == "Sasha" else None)
        monkeypatch.setattr(FakeClient, "search", lambda self, query, filter="songs": [
            {"artist": "Sasha", "browseId": "UCSasha",
             "thumbnails": [{"url": "https://example.invalid/sasha.jpg", "width": 120, "height": 120}]}
        ] if filter == "artists" and "sasha" in query.lower() else [])
        monkeypatch.setattr(candidates, "other_input_songs", lambda *a, **kw: ([], []))

        page.goto(f"{base_url}/road_trip")
        passenger = page.locator(".rt-step").filter(has=page.locator("summary strong", has_text="Passenger music"))
        passenger.locator("summary").click()
        old_form = page.locator(".rt-form").element_handle()
        passenger.locator("input[x-model=artistQuery]").fill("Sasha")
        suggestion = passenger.locator(".rt-artist-suggestion", has_text="Sasha")
        expect(suggestion).to_be_visible()
        expect(suggestion.locator("img.pl-thumb")).to_have_attribute("src", "https://example.invalid/sasha.jpg")
        suggestion.click()

        page.wait_for_function("form => !form.isConnected", arg=old_form)
        expect(passenger.get_by_role("button", name="Remove Sasha", exact=True)).to_be_visible()
        expect(passenger.get_by_role("slider", name="Sasha", exact=True)).to_be_visible()
        expect(passenger.locator(".rt-axis-artist img.pl-thumb")).to_have_attribute(
            "src", "https://example.invalid/sasha.jpg")
        expect(passenger.get_by_role("slider", name="Electronic", exact=True)).to_be_visible()
        expect(passenger.get_by_role("slider", name="Electronic", exact=True)).to_have_value("25")
        expect(passenger.get_by_role("button", name="Remove Electronic", exact=True)).to_be_visible()
        expect(passenger.get_by_role("button", name="Reset genre balance")).to_have_count(0)
        expect(passenger.get_by_role("button", name="Reset artist balance")).to_have_count(0)
        expect(page.locator(".rt-building")).to_be_visible()
        expect(page.locator(".rt-building .rt-building-count")).to_have_text("0 / 5")
        expect(page.locator(".rt-axis-rows").get_by_text("Updating the mix…")).to_have_count(0)
    finally:
        for worker in held:
            worker()
        candidates._ARTIST_GENRE_CACHE.clear()


def test_adding_general_genre_alongside_artist_derived_genre_creates_independent_slider(
        live_road_trip_app, page, monkeypatch):
    base_url, store = live_road_trip_app
    rid = store.road_trip.save_road_trip_recipe(None, "Overlap Duo", 0, [], [], 30, 1000)
    state = road_trip_rec.start_draft(store, store.road_trip.get_road_trip_recipe(rid), 1000, seed=7)
    sasha_id = store.artists.ensure_artist("Sasha", provider="youtube", provider_id="UCSasha")
    sasha_key = f"@artist:{sasha_id}"
    state["inputs"] = {"artists": [sasha_key], "genres": ["Electronic"], "broad_genres": [],
                       "artist_refs": {sasha_key: {"name": "Sasha", "browse_id": "UCSasha"}}}
    state["artist_contexts"] = {sasha_key: {"genre": "Electronic", "year": 1998, "related": []}}
    state["pool"] = [
        {**candidates._candidate(f"s-{i}", f"Sasha {i}", "Sasha", "", None, 300, "theirs", "Electronic", 1998),
         "artist_browse_id": "UCSasha", "artist_ids": [sasha_id], "input": sasha_key, "score": 1.0}
        for i in range(6)
    ]
    state["done_inputs"] = [sasha_key, "Electronic"]
    state["own_facts_left"] = 0
    road_trip_rec.finish_draft(state, store, 1000)
    state["revision"] = uuid4().hex
    store.road_trip.save_road_trip_draft(rid, state, 1000)
    store.road_trip.save_road_trip_recipe(rid, "Overlap Duo", 0, [sasha_key], ["Electronic"], 30, 1000)

    held = []
    dispatch_route_workers(monkeypatch, held.append)
    monkeypatch.setattr(candidates, "other_input_songs", lambda client, kind, name, cap, store=None, decade=None, **kw: (
        [{"video_id": f"broad-{i}", "title": f"Broad {i}", "artist": "Aphex Twin",
          "album": "", "thumbnail": None, "duration": 300, "genre": "Electronic"} for i in range(6)]
        if kind == "genre" else [], []))
    try:
        page.goto(f"{base_url}/road_trip")
        passenger = page.locator(".rt-step").filter(has=page.locator("summary strong", has_text="Passenger music"))
        passenger.locator("summary").click()
        expect(passenger.get_by_role("slider", name="Electronic", exact=True)).to_have_count(1)
        expect(passenger.locator(".rt-axis-context").filter(has_text="Like Sasha")).to_be_visible()

        old_form = page.locator(".rt-form").element_handle()
        passenger.get_by_role("tab", name="Genres", exact=True).click()
        passenger.get_by_role("combobox", name="Add a passenger genre", exact=True).fill("Electronic")
        passenger.locator(".rt-suggestion").get_by_text("Electronic", exact=True).click()

        page.wait_for_function("form => !form.isConnected", arg=old_form)
        expect(passenger.get_by_role("slider", name="Electronic", exact=True)).to_have_count(2)
        expect(passenger.locator(".rt-axis-context").filter(has_text="Like Sasha")).to_have_count(1)
        expect(passenger.get_by_role("button", name="Remove broad Electronic", exact=True)).to_be_visible()
        recipe = store.road_trip.get_road_trip_recipe(rid)
        assert recipe["genres"] == ["Electronic"] and recipe["broad_genres"] == ["Electronic"]

        for worker in held:
            worker()
        held.clear()
        expect(passenger.get_by_role("slider", name="Electronic", exact=True).nth(1)).to_be_enabled(timeout=10000)
        page.reload()
        passenger = page.locator(".rt-step").filter(has=page.locator("summary strong", has_text="Passenger music"))
        passenger.locator("summary").click()
        expect(passenger.get_by_role("slider", name="Electronic", exact=True)).to_have_count(2)
        expect(passenger.locator(".rt-axis-context").filter(has_text="Like Sasha")).to_have_count(1)
        expect(passenger.get_by_role("button", name="Remove broad Electronic", exact=True)).to_be_visible()
        assert any(t["artist"] == "Aphex Twin" for t in store.road_trip.get_road_trip_draft(rid)["picked"])
    finally:
        for worker in held:
            worker()


def test_passenger_artist_sliders_adjust_independently(live_road_trip_app, page):
    base_url, store = live_road_trip_app
    sasha_id = store.artists.ensure_artist("Sasha", provider="youtube", provider_id="UCSasha")
    digweed_id = store.artists.ensure_artist("John Digweed", provider="youtube", provider_id="UCDigweed")
    sasha_key, digweed_key = f"@artist:{sasha_id}", f"@artist:{digweed_id}"
    rid = store.road_trip.save_road_trip_recipe(None, "Duo Intensity", 0, [sasha_key, digweed_key], ["Electronic"], 30, 1000)
    state = road_trip_rec.start_draft(store, store.road_trip.get_road_trip_recipe(rid), 1000, seed=5)
    state["inputs"] = {
        "artists": [sasha_key, digweed_key],
        "genres": ["Electronic"],
        "broad_genres": [],
        "artist_refs": {
            sasha_key: {"name": "Sasha", "browse_id": "UCSasha"},
            digweed_key: {"name": "John Digweed", "browse_id": "UCDigweed"},
        },
    }
    pool = []
    for i in range(6):
        s_row = candidates._candidate(f"s-{i}", f"Sasha {i}", "Sasha", "", None, 300, "theirs", "Electronic", 1998)
        s_row.update(artist_browse_id="UCSasha", artist_ids=[sasha_id], input=sasha_key, score=1.0)
        d_row = candidates._candidate(f"d-{i}", f"Digweed {i}", "John Digweed", "", None, 300, "theirs", "Electronic", 2001)
        d_row.update(artist_browse_id="UCDigweed", artist_ids=[digweed_id], input=digweed_key, score=1.0)
        pool.extend((s_row, d_row))
    state["pool"] = pool
    state["done_inputs"] = [sasha_key, digweed_key, "Electronic"]
    state["own_facts_left"] = 0
    road_trip_rec.finish_draft(state, store, 1000)
    state["revision"] = uuid4().hex
    store.road_trip.save_road_trip_draft(rid, state, 1000)

    page.goto(f"{base_url}/road_trip")
    passenger = page.locator(".rt-step").filter(has=page.locator("summary strong", has_text="Passenger music"))
    passenger.locator("summary").click()

    sasha_slider = passenger.get_by_role("slider", name="Sasha", exact=True)
    digweed_slider = passenger.get_by_role("slider", name="John Digweed", exact=True)
    expect(sasha_slider).to_have_value("50")
    expect(digweed_slider).to_have_value("50")

    old_rows = passenger.locator(".rt-axis-rows.is-artist").element_handle()
    digweed_slider.evaluate("""(el, val) => {
        el.value = val;
        el.dispatchEvent(new Event('input', { bubbles: true }));
    }""", "90")
    expect(sasha_slider).to_have_value("50")
    expect(digweed_slider).to_have_value("90")
    digweed_slider.dispatch_event("change")
    page.wait_for_function("el => !el.isConnected", arg=old_rows)

    expect(passenger.get_by_role("slider", name="Sasha", exact=True)).to_have_value("50")
    expect(passenger.get_by_role("slider", name="John Digweed", exact=True)).to_have_value("90")
    targets = store.road_trip.get_road_trip_draft(rid)["targets"]["theirs"]
    assert targets[f"artist:{digweed_key}"] == 0.9
    assert f"artist:{sasha_key}" not in targets


def test_middle_year_slider_remains_draggable_during_widening(live_road_trip_app, page, monkeypatch):
    base_url, store = live_road_trip_app
    sasha_id = store.artists.ensure_artist("Sasha", provider="youtube", provider_id="UCSasha")
    sasha_key = f"@artist:{sasha_id}"
    rid = store.road_trip.save_road_trip_recipe(None, "Year Widening", 0, [sasha_key], ["Electronic"], 30, 1000)
    state = road_trip_rec.start_draft(store, store.road_trip.get_road_trip_recipe(rid), 1000, seed=5)
    state["inputs"] = {
        "artists": [sasha_key], "genres": ["Electronic"], "broad_genres": [],
        "artist_refs": {sasha_key: {"name": "Sasha", "browse_id": "UCSasha"}},
    }
    state["pool"] = [
        {**candidates._candidate(f"e-{i}", f"Recent {i}", "Other", "", None, 300, "theirs", "Electronic", year),
         "input": "Electronic", "score": 1.0}
        for i, year in enumerate((1995, 2015, 2022, 2023, 2024, 2025))
    ]
    state["done_inputs"] = [sasha_key, "Electronic"]
    state["own_facts_left"] = 0
    state["targets"]["theirs"] = {"era:1990": 0.0, "era:2010": 0.0, "era:2020": 1.0}
    road_trip_rec.finish_draft(state, store, 1000)
    state["revision"] = uuid4().hex
    store.road_trip.save_road_trip_draft(rid, state, 1000)

    held = []
    dispatch_route_workers(monkeypatch, held.append)
    try:
        page.goto(f"{base_url}/road_trip")
        passenger = page.locator(".rt-step").filter(has=page.locator("summary strong", has_text="Passenger music"))
        passenger.locator("summary").click()

        s1990 = passenger.get_by_role("slider", name="1990s", exact=True)
        expect(s1990).to_have_value("0")
        old_rows = passenger.locator(".rt-axis-rows.is-era").element_handle()
        s1990.evaluate("""(el, val) => {
            el.value = val;
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
        }""", "43")
        page.wait_for_function("el => !el.isConnected", arg=old_rows)
        assert store.road_trip.get_road_trip_draft(rid)["building"] is True

        s2010 = passenger.get_by_role("slider", name="2010s", exact=True)
        expect(s2010).to_be_enabled()
        old_rows = passenger.locator(".rt-axis-rows.is-era").element_handle()
        s2010.evaluate("""(el, val) => {
            el.value = val;
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
        }""", "35")
        page.wait_for_function("el => !el.isConnected", arg=old_rows)

        expect(passenger.get_by_role("slider", name="2010s", exact=True)).to_have_value("35")
        assert store.road_trip.get_road_trip_draft(rid)["targets"]["theirs"]["era:2010"] == 0.35
    finally:
        for worker in held:
            worker()


def test_new_playlist_shows_blend_third_and_prebuild_sliders_carry_into_build(
        live_road_trip_app, page, monkeypatch):
    base_url, store = live_road_trip_app
    candidates._ARTIST_GENRE_CACHE.clear()
    try:
        dispatch_route_workers(monkeypatch, lambda fn: fn())
        monkeypatch.setattr(candidates, "artist_genre", _REAL_ARTIST_GENRE)
        monkeypatch.setattr(candidates.lastfm, "api_key", lambda s: "test-key")
        monkeypatch.setattr(
            candidates.lastfm, "artist_genre",
            lambda artist, key, matcher=None: {"John Digweed": "Dance", "Sasha": "Electronic"}.get(artist),
        )

        def fake_search(self, query, filter="songs"):
            if filter != "artists":
                return []
            q = query.lower()
            if "digweed" in q:
                return [{"artist": "John Digweed", "browseId": "UCDigweed", "thumbnails": []}]
            if "sasha" in q:
                return [{"artist": "Sasha", "browseId": "UCSasha", "thumbnails": []}]
            return []

        monkeypatch.setattr(FakeClient, "search", fake_search)

        def fake_songs(client, kind, name, cap, store=None, decade=None, browse_id=None):
            if kind == "artist" and (browse_id == "UCDigweed" or "Digweed" in name):
                return ([{"video_id": f"td-{i}", "title": f"Digweed {i}", "artist": "John Digweed",
                          "album": "", "thumbnail": None, "duration": 300, "genre": "Dance",
                          "artist_browse_id": "UCDigweed"} for i in range(6)], [])
            if kind == "artist" and (browse_id == "UCSasha" or "Sasha" in name):
                return ([{"video_id": f"ts-{i}", "title": f"Sasha {i}", "artist": "Sasha",
                          "album": "", "thumbnail": None, "duration": 300, "genre": "Electronic",
                          "artist_browse_id": "UCSasha"} for i in range(6)], [])
            return ([{"video_id": f"tg-{name}-{i}", "title": f"Genre {name} {i}", "artist": f"Other {name} {i}",
                      "album": "", "thumbnail": None, "duration": 300, "genre": name} for i in range(6)], [])

        monkeypatch.setattr(candidates, "other_input_songs", fake_songs)

        page.goto(f"{base_url}/road_trip")
        expect(page.locator(".rt-balance-control")).to_contain_text("Blend 33%")

        passenger = page.locator(".rt-step").filter(has=page.locator("summary strong", has_text="Passenger music"))
        passenger.locator("summary").click()

        passenger.locator("input[x-model=artistQuery]").fill("John Digweed")
        passenger.locator(".rt-artist-suggestion", has_text="John Digweed").click()
        expect(passenger.get_by_role("slider", name="John Digweed", exact=True)).to_have_value("50")
        expect(passenger.get_by_role("slider", name="Dance", exact=True)).to_have_value("100")

        passenger.locator("input[x-model=artistQuery]").fill("Sasha")
        passenger.locator(".rt-artist-suggestion", has_text="Sasha").click()
        expect(passenger.get_by_role("slider", name="Sasha", exact=True)).to_have_value("50")
        expect(passenger.get_by_role("slider", name="Dance", exact=True)).to_have_value("50")
        expect(passenger.get_by_role("slider", name="Electronic", exact=True)).to_have_value("50")
        expect(passenger.locator(".rt-picked-tags")).to_have_count(0)

        digweed_slider = passenger.get_by_role("slider", name="John Digweed", exact=True)
        digweed_slider.evaluate("""(el, val) => {
            el.value = val;
            el.dispatchEvent(new Event('input', { bubbles: true }));
        }""", "80")
        expect(digweed_slider).to_have_value("80")
        expect(passenger.get_by_role("slider", name="Sasha", exact=True)).to_have_value("50")

        your_music = page.locator(".rt-step").filter(has=page.locator("summary strong", has_text="Your music"))
        your_music.locator("summary").click()
        expect(your_music.get_by_role("tab", name="Boost", exact=True)).to_have_attribute("aria-selected", "true")
        your_music.get_by_role("combobox", name="Bring one of your genres forward", exact=True).fill("Rock")
        your_music.locator(".rt-suggestion").get_by_text("Rock", exact=True).click()
        expect(your_music.get_by_role("slider", name="Your Rock", exact=True)).to_have_value("100")

        # Leave Route name blank; Build auto-names it from selected artists.
        expect(page.get_by_role("button", name="Save route")).to_have_count(0)
        page.get_by_role("button", name="Build playlist", exact=True).click()
        expect(page.locator(".rt-draft")).to_be_visible()

        draft_entry = store.road_trip.latest_road_trip_draft()
        assert draft_entry is not None
        assert draft_entry["state"]["name"] == "John Digweed & Sasha"
        targets = draft_entry["state"]["targets"]["theirs"]
        digweed_key = next(k for k in targets if k.startswith("artist:"))
        assert targets[digweed_key] == 0.8
        assert draft_entry["state"]["targets"]["mine"]["genre:Rock"] == 1.0

        passenger = page.locator(".rt-step").filter(has=page.locator("summary strong", has_text="Passenger music"))
        passenger.locator("summary").click()
        expect(passenger.get_by_role("slider", name="John Digweed", exact=True)).to_have_value("80")
        expect(passenger.get_by_role("slider", name="Sasha", exact=True)).to_have_value("50")

        old_form = page.locator(".rt-form").element_handle()
        page.get_by_role("button", name="New route", exact=True).click()
        page.wait_for_function("form => !form.isConnected", arg=old_form)
        expect(page.locator("#rt-balance")).to_have_attribute("style", re.compile(r"--yours:\s*34%.*--blend-end:\s*67%"))
        expect(page.locator(".rt-balance-control")).to_contain_text("Blend 33%")
    finally:
        candidates._ARTIST_GENRE_CACHE.clear()
