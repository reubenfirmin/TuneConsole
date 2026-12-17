"""Radio's app-owned launch, receipt recovery, and launcher interactions in the real UI."""
import json
import re
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.template_support import web_templates
from playwright.sync_api import expect
from tests.browser.radio_ui_support import radio_ui, radio_ui_routes
from tests.radio_session_support import (
    completed_radio_schema, completed_radio_store, play, uncontended_poc,
)
from tests.test_radio_session import settled
from yt_playlist.rec import choice_evidence
from yt_playlist.web.routes.radio_session import build as radio_routes


@pytest.fixture
def home_pages_only(home_pages_only, monkeypatch):
    from yt_playlist.web import app as webapp

    home_routes = webapp.build_all
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [*home_routes(ctx), radio_routes(ctx)])


def test_app_slot_rotations_and_return_to_saved_song_appear_in_desktop_history(
        page, radio_ui, uncontended_poc, output_path):
    from pathlib import Path

    controller, remote, *_ = uncontended_poc
    clock = [1234.0]
    controller.ctx.now_fn = controller.listening.now_fn = lambda: clock[0]
    controller.ctx.templates = web_templates()
    app = FastAPI()
    app.include_router(radio_routes(controller.ctx))

    with ThreadPoolExecutor(max_workers=1) as worker, TestClient(app) as client:
        assert worker.submit(controller.start).result()['ok']
        worker.submit(settled, controller).result()
        for song in ('v1', 'v2', 'v3'):
            worker.submit(play, controller, song).result()

        def playlist(route):
            response = client.get("/radio/playlist")
            route.fulfill(status=response.status_code, content_type="text/html", body=response.text)

        page.route("**/radio/playlist", playlist)
        radio_ui.state = controller.status()
        rows = page.locator(".radio-session table tbody tr[data-vid]")
        expect(rows).to_have_count(3, timeout=6000)
        rows.first.locator('.pl-play').focus()
        page.evaluate("""() => {
            window.playButton = document.activeElement;
            window.historyArt = document.querySelector('.radio-history-art');
            window.fadedRows = [];
            document.addEventListener('transitionstart', event => {
                if (event.target.matches('.radio-history tr') && event.propertyName === 'opacity')
                    fadedRows.push(event.target.dataset.vid);
            });
        }""")

        clock[0] += 165
        worker.submit(play, controller, "v3").result()
        history = ["v1", "v2", "v3"]
        for song in ('v4', 'v5', 'v4'):
            rows.evaluate_all("rows => { window.previousPlays = rows }")
            worker.submit(play, controller, song).result()
            radio_ui.state = controller.status()
            entry = worker.submit(controller.recordings.entries, controller.session,
                                  position=controller.session.position, count=1).result()[0]
            # A display-only player snapshot highlights the actual song. The
            # domain rotation above must complete before this snapshot exists.
            radio_ui.playing = {'video_id': song, 'paused': False, 'queue_entry': entry}
            history.append(song)
            expect(rows).to_have_count(len(history), timeout=6000)
            assert rows.evaluate_all("rows => rows.map(row => row.dataset.vid)") == history
            expect(rows.last).to_have_attribute("aria-current", "true")
            expect(page.locator(".radio-session tr[aria-current=true]")).to_have_count(1)
            assert rows.evaluate_all("""rows => previousPlays.every((row, i) => rows[i] === row)
                && document.activeElement === playButton && historyArt.isConnected""")
            page.wait_for_function("count => fadedRows.length >= count", arg=len(history) - 3, timeout=3000)
            assert page.evaluate("fadedRows") == history[3:]
        assert controller.ctx.bridge.now_playing is None
        assert controller.ctx.store.history.play_events_since(0) == []
        page.screenshot(path=Path(output_path) / 'radio-app-slot-history.png')






@pytest.mark.parametrize('entry', ['tab'])
def test_launch_reveals_stream_slots_from_app_preparation_while_history_is_pending(page, radio_ui_routes, live_app, entry):
    api = radio_ui_routes
    if entry == 'direct':
        page.goto(f'{live_app}/?panel=radio')
    if entry == 'tab':
        page.goto(f'{live_app}/?panel=directions')
        expect(page.get_by_role('tab', name='Mix tapes', exact=True)).to_have_attribute('aria-selected', 'true')
        page.get_by_role('tab', name='On air', exact=True).click()
    page.locator(".radio-seed").first.click()
    launch = page.get_by_role("status", name="Starting radio")
    expect(launch).to_be_visible()
    expect(launch).to_contain_text("Finding your frequency")
    expect(page.locator(".radio-seeds")).to_be_hidden()
    expect(page.locator(".radio-session")).to_be_hidden()
    expect(launch.locator(".gen-node")).to_have_count(8)
    expect(launch).to_have_css("opacity", "1")
    expect(launch.locator("button:visible, a:visible")).to_have_count(0)

    api.state = {**api.ready, "tracks": api.tracks[:1], "directions": [], "position": 0}
    api.hold_playlist = True
    assert len(api.starts) == 1
    assert api.starts[0].request.post_data_json["recording_key"] == api.tracks[0]['key']
    api.starts.pop().fulfill(json={"ok": True, **api.state})
    session = page.locator(".radio-session")
    expect(session).to_be_visible()
    expect(launch).to_be_hidden()
    # App preparation alone reveals the stream slots. No provider output or
    # command completion is required while the independent history read waits.
    expect(session).to_be_visible(timeout=6000)
    expect(launch).to_be_hidden()
    expect(session.locator("table")).to_have_count(0)
    slots = session.locator(".radio-direction")
    expect(slots).to_have_count(4)
    expect(session.locator(".radio-direction-tuning:visible")).to_have_count(4)
    expect(session.locator(".radio-direction-tuning .radio-pending-waves")).to_have_count(4)
    for index, slot in enumerate(slots.all(), start=1):
        expect(slot.locator('.radio-direction-heading')).to_have_attribute('aria-label', f'Stream {index}, tuning')
        expect(slot.locator('.radio-direction-heading')).to_be_disabled()
        centered = slot.evaluate('''element => {
          const label = element.querySelector('.radio-pending-waves').getBoundingClientRect();
          const card = element.getBoundingClientRect();
          return Math.abs((label.left + label.right) / 2 - (card.left + card.right) / 2) < 2;
        }''')
        assert centered
    expect(slots.first.locator(".radio-proposed-track")).to_have_count(0)
    if entry == 'hash':
        api.push_live('radio')
        expect(session).to_be_visible()
        expect(launch).to_be_hidden()

    api.state = {**api.state, "starting": False, "position": 0, "tracks": api.tracks[:3], "local_id": 1}
    expect(slots.first.locator(".radio-proposed-track")).to_have_count(2)
    expect(slots.first.locator(".radio-proposed-art").first).to_be_disabled()
    expect(launch).to_be_hidden()

    # A new menu can arrive while the original history request is still open.
    api.state = api.ready
    expect(session.locator(".radio-direction-tuning:visible")).to_have_count(0, timeout=6000)
    expect(slots.nth(1).locator(".radio-direction-heading")).to_be_enabled()
    expect(session.locator("table")).to_have_count(0)
    api.hold_playlist = False
    for route in api.playlists:
        route.fulfill(content_type="text/html", body=api.playlist)
    expect(session.locator("table")).to_be_visible(timeout=6000)
    expect(launch).to_be_hidden()
    for thumbnail in session.locator('.radio-proposed-art, .radio-proposed-image').all():
        box = thumbnail.bounding_box()
        assert box['width'] == pytest.approx(box['height'], abs=1)


def test_empty_seed_offer_recovers_while_on_air_stays_open(page, radio_ui_routes, live_app, store):
    store.settings.set_setting('radio_seed_offer', '{"tracks": [], "menu_id": null}')
    page.add_init_script("sessionStorage.removeItem('radio-view')")
    requests = []

    def seeds(route):
        requests.append(route.request)
        if len(requests) == 1:
            route.fulfill(json={'tracks': [], 'menu_id': None})
        else:
            tracks = [dict(track, thumbnail=None) for track in radio_ui_routes.tracks]
            route.fulfill(json={'tracks': tracks, 'menu_id': 'seeds'})

    page.route('**/radio/seeds', seeds)
    page.goto(f'{live_app}/?panel=directions')
    page.get_by_role('tab', name='On air', exact=True).click()
    expect(page.get_by_role('tab', name='On air', exact=True)).to_have_attribute('aria-selected', 'true')
    expect(page.get_by_role('button', name='Find starter songs', exact=True)).to_be_visible()
    expect(page.get_by_text('Starter songs aren’t available yet.')).to_have_count(0)
    with page.expect_response('**/radio/seeds'):
        radio_ui_routes.state = {'active': False}
    expect(page.locator('.radio-seed-start').first).to_be_visible(timeout=6000)
    expect(page.locator('.radio-seed-info').first).to_have_css('opacity', '1')
    expect(page.locator('.radio-seed-info strong').first).to_have_text(radio_ui_routes.tracks[0]['title'])
    expect(page.locator('.radio-seed-wait')).to_be_hidden()
    assert len(requests) == 2


def test_starter_titles_are_visible_while_cover_art_is_pending(page, radio_ui_routes, live_app, pytestconfig):
    from pathlib import Path

    pending = []
    page.route('**/radio-art/0.svg', lambda route: pending.append(route))
    page.goto(f'{live_app}/?panel=radio', wait_until='domcontentloaded')
    first = page.locator('.radio-seed').first
    try:
        expect(first.locator('.radio-seed-start')).to_be_visible(timeout=12000)
        expect(first.locator('.radio-seed-art img')).to_have_count(1)
        art = first.locator('.radio-seed-art').bounding_box()
        assert art['width'] == pytest.approx(art['height'], abs=1)
        expect(first.locator('.radio-seed-info strong')).to_have_text(radio_ui_routes.tracks[0]['title'])
        expect(first.locator('.radio-seed-info')).to_have_css('opacity', '1')
        assert pending, 'The cover must still be loading when the label is checked'
        page.locator('.radio-seeds').screenshot(path=Path(pytestconfig.getoption('--output')) / 'radio-seeds-pending-cover.png')
    finally:
        for route in pending:
            route.abort()


def test_starter_refresh_ignores_cached_choices_and_uses_current_menu(page, radio_ui_routes, live_app, store):
    store.settings.delete_setting('radio_seed_offer')
    page.add_init_script(f'''sessionStorage.setItem('radio-view', {json.dumps(json.dumps({
        'seeds': [{**radio_ui_routes.tracks[0], 'video_id': 'old-video', 'key': 'old'}],
        'seedMenu': 'old-menu',
    }))});''')
    requests = []
    page.route('**/radio/seeds', lambda route: requests.append(route))
    page.goto(f'{live_app}/?panel=directions')
    with page.expect_request('**/radio/seeds'):
        page.get_by_role('tab', name='On air', exact=True).click()
    expect(page.locator('.radio-seed-start')).to_have_count(0)
    requests[0].fulfill(json={'tracks': [], 'menu_id': None})
    expect(page.locator('.radio-seed-start')).to_have_count(0)

    with page.expect_request('**/radio/seeds'):
        page.evaluate("() => { const radio = Alpine.$data(document.querySelector('.radio-home')); radio.seedRetryAt = 0; radio.loadSeeds(); }")
    expect(page.locator('.radio-seed-start')).to_have_count(0)
    requests[1].fulfill(json={'tracks': radio_ui_routes.tracks, 'menu_id': 'current-menu'})
    starter = page.locator('.radio-seed-start').first
    expect(starter).to_be_enabled()
    expect(starter).to_have_attribute('data-choice-opportunity', 'current-menu')
    expect(page.locator('[data-choice-opportunity="old-menu"]')).to_have_count(0)


@pytest.mark.parametrize('entry', ['direct'])
def test_missing_starter_offer_reads_playable_library(page, radio_ui_routes, live_app, store, entry):
    store.settings.delete_setting('radio_seed_offer')
    page.add_init_script("sessionStorage.removeItem('radio-view')")
    page.unroute('**/radio/seeds')
    suffix = {'tab': '?panel=directions', 'hash': '#radio', 'direct': '?panel=radio'}[entry]
    if entry == 'hash':
        page.goto(f'{live_app}/?panel=directions')
    page.goto(f'{live_app}/{suffix}')
    if entry == 'tab':
        page.get_by_role('tab', name='On air', exact=True).click()
    starter = page.locator('.radio-seed-start').first
    expect(starter).to_be_visible()
    expect(starter).to_have_attribute('data-choice-opportunity', re.compile(r'^[0-9a-f]{32}$'))
    expect(page.get_by_text('Starter songs aren’t available yet.')).to_have_count(0)


def test_radio_seed_exposure_requires_positive_visible_area(page, radio_ui_routes, live_app, store):
    menu = 'radio-picker-exposure'
    choices = [{'id': song['video_id'], 'position': i, 'tracks': [song], 'intent': 'seed'}
               for i, song in enumerate(radio_ui_routes.tracks, start=1)]
    choice_evidence.issue(store, 'radio', choices, 1, context={}, opportunity_id=menu)
    offer = {'tracks': radio_ui_routes.tracks, 'menu_id': menu}
    store.settings.set_setting('radio_seed_offer', json.dumps(offer))
    page.route('**/radio/seeds', lambda route: route.fulfill(json=offer))
    page.add_init_script('''document.addEventListener('DOMContentLoaded', () => {
      const style = document.createElement('style');
      style.textContent = '.radio-seed:first-of-type .radio-seed-start { height: 0 !important; }';
      document.head.append(style);
    });''')
    reported = []

    def _choice_items(request):
        data = request.post_data_json or {}
        return data.get('items', [data])

    def report(request):
        if request.url.endswith('/home/listening-response'):
            for data in _choice_items(request):
                if data.get('opportunity_id') == menu and data.get('kind') == 'visible':
                    reported.append(data['option_id'])

    page.on('request', report)
    with page.expect_response(lambda response: response.url.endswith('/home/listening-response')
                              and any(item.get('option_id') == 'radio1'
                                      for item in _choice_items(response.request))) as exposure:
        page.goto(f'{live_app}/?panel=directions')
        page.get_by_role('tab', name='On air', exact=True).click()
    assert exposure.value.status == 204
    seeds = page.locator('.radio-seed-start')
    expect(seeds.nth(1)).to_be_visible()
    assert seeds.first.evaluate('''el => new Promise(resolve => {
      const observer = new IntersectionObserver(([entry]) => {
        observer.disconnect();
        resolve([entry.isIntersecting, entry.intersectionRatio, entry.intersectionRect.height]);
      });
      observer.observe(el);
    })''') == [True, 1, 0]
    assert 'radio1' in reported and 'radio0' not in reported


def test_radio_stream_exposure_reports_only_visible_options(page, radio_ui):
    menu = 'stream-visibility'
    reported = []
    page.add_style_tag(content='.radio-direction[data-slot="2"] .radio-direction-heading { display: none !important; }')

    def _choice_items(request):
        data = request.post_data_json or {}
        return data.get('items', [data])

    def report(request):
        for body in _choice_items(request):
            if body.get('opportunity_id') == menu and body.get('kind') == 'visible':
                reported.append(body['option_id'])

    page.on('request', lambda request: report(request) if request.url.endswith('/home/listening-response') else None)
    with page.expect_request(lambda request: request.url.endswith('/home/listening-response')
                             and any(item.get('option_id') == 'direction1' for item in _choice_items(request))):
        radio_ui.state = {**radio_ui.ready, 'menu_id': menu}
    hidden = page.locator('.radio-direction[data-slot="2"] .radio-direction-heading')
    expect(hidden).to_have_attribute('data-choice-opportunity', menu)
    expect(hidden).to_be_hidden()
    assert 'direction2' not in reported




@pytest.mark.parametrize('interruption', ['provider'])
def test_interrupted_start_reconciles_same_job_after_reload_without_replaying_audio(page, radio_ui, interruption):
    starts = []

    def start(route):
        starts.append(route.request.post_data_json)
        assert len(starts) == 1, 'Recovery must read the admitted job rather than submit it again'
        if interruption == 'network':
            route.abort('failed')
        else:
            route.fulfill(json={'ok': False, 'launch_outcome': 'uncertain'})

    page.route('**/radio/start', start)
    seed = page.locator('.radio-seed-start').first
    interrupted = (page.expect_event('requestfailed', lambda request: request.url.endswith('/radio/start'))
                   if interruption == 'network' else page.expect_response('**/radio/start'))
    with interrupted:
        seed.click()

    loader = page.get_by_role('status', name='Starting radio')
    expect(seed).to_be_hidden()
    expect(loader).to_be_visible()
    assert len(radio_ui.plays) == 1
    token = radio_ui.playing['playback_id']
    page.reload()
    expect(seed).to_be_hidden()
    expect(loader).to_be_visible()
    assert len(starts) == 1
    attempt = starts[0]['launch_id']
    assert page.evaluate('JSON.parse(sessionStorage.getItem("radio-launch")).id') == attempt
    radio_ui.state = {**radio_ui.ready, 'launch_id': attempt}
    radio_ui.launches[attempt] = {'ok': True, **radio_ui.state}
    assert starts[0]['seed_playback_id'] == token
    assert radio_ui.plays[0]['playbackId'] == token
    assert len(radio_ui.plays) == 1 and radio_ui.playing['playback_id'] == token
    expect(page.locator(".radio-session")).to_be_visible(timeout=6000)
    expect(loader).to_be_hidden()
    assert attempt in radio_ui.launch_reads and len(starts) == 1
    assert page.evaluate('sessionStorage.getItem("radio-launch")') is None


@pytest.mark.parametrize('first_stop', ['lost-response'])
def test_uncertain_launch_retains_pending_view_and_new_selection_requires_stop_receipt(page, radio_ui, first_stop):
    api = radio_ui
    starts, stops = [], []
    pending = []
    messages = []
    page.on('console', lambda message: messages.append(message.text))

    def start(route):
        request = route.request.post_data_json
        starts.append(request)
        assert api.plays
        assert request['seed_playback_id'] == api.plays[-1]['playbackId']
        if len(starts) == 1:
            pending.append(request['launch_id'])
            route.abort('failed')
        else:
            assert not pending, 'A new session requires a confirmed stop receipt'
            api.state = {**api.ready, 'launch_id': request['launch_id'],
                         'entries': [{**api.ready['entries'][0], **api.entry(api.tracks[1])}]}
            route.fulfill(json={'ok': True, **api.state})

    def stop(route):
        stops.append(route.request.post_data_json)
        if len(stops) == 1 and first_stop == 'failed-write':
            route.fulfill(status=500, json={'ok': False})
            return
        pending.clear()
        if len(stops) == 1 and first_stop == 'lost-response':
            route.abort('failed')
        else:
            route.fulfill(json={'ok': True, 'active': False})

    page.route('**/radio/start', start)
    page.route('**/radio/stop', stop)
    first = page.locator('.radio-seed-start').first
    with page.expect_event('requestfailed', lambda request: request.url.endswith('/radio/start')):
        first.click()
    loader = page.get_by_role('status', name='Starting radio')
    expect(first).to_be_hidden()
    expect(loader).to_be_visible()
    token = api.playing['playback_id']
    page.reload()
    expect(loader).to_be_visible()
    expect(page.locator('.radio-seeds')).to_be_hidden()
    # A pending receipt retains the launch view. Exercise the existing app
    # selection entry point directly, rather than inventing a picker control
    # inside that retained presentation.
    page.evaluate('song => Alpine.$data(document.querySelector(".radio-home")).start(song)', api.tracks[0])
    assert starts[0]['launch_id'] in api.launch_reads
    launch_id = starts[0]['launch_id']
    assert [request['launch_id'] for request in starts] == [launch_id]
    assert len(api.plays) == 1 and api.playing['playback_id'] == token

    expected_stops = [{'launch_id': launch_id}]
    if first_stop != 'confirmed':
        with page.expect_request('**/radio/stop'):
            page.evaluate('song => Alpine.$data(document.querySelector(".radio-home")).start(song)', api.tracks[1])
        expect(page.locator('.radio-seeds')).to_be_hidden()
        expect(loader).to_be_visible()
        assert page.evaluate('JSON.parse(sessionStorage.getItem("radio-launch")).id') == launch_id
        assert bool(pending) == (first_stop == 'failed-write')
        assert len(stops) == 1 and len(starts) == 1 and len(api.plays) == 1
        assert api.playing['playback_id'] == token
        page.reload()
        expect(loader).to_be_visible()
        expect(page.locator('.radio-seeds')).to_be_hidden()
        expected_stops.append({'launch_id': launch_id})
    result = page.evaluate('''async song => {
      const radio = Alpine.$data(document.querySelector('.radio-home'));
      await radio.start(song);
      return {state: radio.state, busy: radio.busy, uncertain: radio.launchUncertain,
        player: window.playbackController.state()};
    }''', api.tracks[1])
    assert len(starts) == 2, json.dumps({'result': result, 'stops': stops, 'plays': api.plays,
        'seeds': [route.request.post_data_json for route in api.seeds], 'console': messages})
    assert stops == expected_stops
    assert len(starts) == 2 and starts[-1]['launch_id'] != launch_id
    assert len(api.plays) == 2 and api.playing['video_id'] == api.tracks[1]['video_id']
    expect(page.locator('.radio-session')).to_be_visible()
    assert page.evaluate('sessionStorage.getItem("radio-launch")') is None


def test_rejected_launch_returns_keyboard_focus_to_picker(page, radio_ui):
    radio_ui.hold_seed = True
    first = page.locator('.radio-seed-start').first
    expect(first).to_be_visible()
    expect(first).to_be_enabled()
    first.focus()
    expect(first).to_be_focused()
    with page.expect_request('**/radio/seed'):
        page.keyboard.press('Enter')
    page.evaluate('''() => {
      const grid = document.querySelector('.radio-seeds');
      const reveal = grid._x_doShow;
      grid._x_doShow = () => { window.revealRadioSeeds = reveal; };
    }''')
    radio_ui.seeds[0].fulfill(json={'ok': False})
    page.wait_for_function("typeof window.revealRadioSeeds === 'function'")
    page.evaluate('() => Alpine.nextTick()')
    expect(first).to_be_hidden()
    expect(first).not_to_be_focused()
    page.evaluate('() => window.revealRadioSeeds()')

    expect(first).to_be_visible()
    expect(first).to_be_enabled()
    expect(first).to_be_focused()
    assert radio_ui.stops == []
    assert len(radio_ui.seeds) == 1 and not radio_ui.starts and not radio_ui.plays
    assert page.evaluate('sessionStorage.getItem("radio-launch")') is None


def test_unconfirmed_launch_picks_up_late_app_job_receipt_automatically(page, radio_ui, output_path):
    from pathlib import Path

    starts = []

    def fail_start(route):
        starts.append(route.request.post_data_json)
        route.abort('failed')

    page.route('**/radio/start', fail_start)
    seed = page.locator('.radio-seed-start').first
    with page.expect_event('requestfailed', lambda request: request.url.endswith('/radio/start')):
        seed.click()
    attempt = starts[0]['launch_id']
    expect(seed).to_be_hidden()
    expect(page.locator('.radio-launch')).to_be_visible()
    expect(page.locator('.radio-launch button:visible, .radio-launch a:visible')).to_have_count(0)
    page.screenshot(path=Path(output_path) / 'radio-launch-unconfirmed.png')

    radio_ui.state = {**radio_ui.ready, 'launch_id': attempt}
    radio_ui.launches[attempt] = {'ok': True, **radio_ui.state}
    expect(page.locator('.radio-session')).to_be_visible()
    expect(page.locator('.radio-launch')).to_be_hidden()
    assert page.evaluate('sessionStorage.getItem("radio-launch")') is None
    assert len(starts) == 1
    assert attempt in radio_ui.launch_reads
    assert radio_ui.stops == []


def test_history_metadata_keeps_existing_controls_and_updates_only_changed_cells(page, radio_ui):
    api = radio_ui
    template = web_templates().get_template('_partials/radio_playlist.html')
    api.playlist = template.render(session=api.ready, tracks=api.tracks)
    api.state = api.ready
    row = page.locator('.radio-history tr').first
    expect(row).to_be_visible()
    page.locator('.radio-menu summary').click()
    page.evaluate("""() => {
        window.originalCells = [...document.querySelector('.radio-history tr').cells];
        window.originalOptions = document.querySelector('.radio-menu');
    }""")
    with page.expect_response('**/radio/playlist'):
        api.state = {**api.ready, 'metadata_revision': 1}
    page.wait_for_function("!Alpine.$data(document.querySelector('.radio-home')).playlistRequest")
    assert row.evaluate('row => originalCells.every((cell, i) => row.cells[i] === cell)')
    api.tracks[0].update(duration=182, year=2007)
    api.playlist = template.render(session=api.ready, tracks=api.tracks)
    api.state = {**api.ready, 'metadata_revision': 2}
    expect(row).to_contain_text('3:02')
    expect(row).to_contain_text('2007')
    assert row.evaluate("""row => originalCells.every((cell, i) => [6, 8].includes(i) || row.cells[i] === cell)
        && JSON.parse(row.querySelector('.song-menu-trigger').dataset.song).duration === 182
        && originalOptions.isConnected && originalOptions.open""")
    page.locator('.radio-menu summary').click()
    play = row.locator('.pl-play')
    play.focus()
    api.tracks[0].update(title='Corrected title', radio_position=2)
    api.playlist = template.render(session=api.ready, tracks=api.tracks)
    api.state = {**api.ready, 'metadata_revision': 3}
    expect(row.locator('.ptitle')).to_have_text('Corrected title')
    expect(play).to_have_attribute('data-radio-position', '2')
    expect(play).to_have_attribute('aria-label', 'Play Corrected title')
    expect(play).to_be_focused()
    assert row.evaluate('row => originalCells[1] === row.cells[1]')


def test_resuming_session_waits_for_history_and_keeps_it_visible_during_refresh(page, radio_ui):
    api = radio_ui
    api.hold_playlist = True
    with page.expect_request("**/radio/playlist", timeout=6000):
        api.state = api.ready
    launch = page.get_by_role("status", name="Starting radio")
    expect(launch).to_be_visible(timeout=6000)
    expect(launch).to_contain_text("Returning to your radio")
    expect(launch.locator("button:visible, a:visible")).to_have_count(0)
    session = page.locator('.radio-session')
    expect(session).to_be_hidden()
    expect(page.locator('.radio-directions')).to_be_hidden()
    api.hold_playlist = False
    api.playlists.pop().fulfill(content_type='text/html', body=api.playlist)
    expect(session).to_be_visible(timeout=6000)
    expect(session.locator('table')).to_be_visible()
    expect(launch).to_be_hidden()

    # Later metadata refreshes retain the complete session while fetching its table.
    api.hold_playlist = True
    with page.expect_request("**/radio/playlist", timeout=6000):
        api.state = {**api.ready, 'metadata_revision': 1}
    expect(session).to_be_visible()
    expect(launch).to_be_hidden()
    api.hold_playlist = False
    api.playlists.pop().fulfill(content_type='text/html', body=api.playlist)
    expect(session).to_be_visible()



def test_socket_loss_preserves_session_and_recovers_quietly(page, radio_ui):
    api = radio_ui
    api.state = api.ready
    expect(page.locator(".radio-session table")).to_be_visible(timeout=6000)

    api.disconnect()
    expect(page.locator(".radio-session table")).to_be_visible()
    expect(page.locator(".radio-seeds")).to_be_hidden()
    expect(page.locator(".radio-home").get_by_role("alert")).to_be_hidden()

    api.state = {"active": False}
    expect(page.locator(".radio-seeds")).to_be_visible(timeout=6000)
    expect(page.locator(".radio-home").get_by_role("alert")).to_be_hidden()
