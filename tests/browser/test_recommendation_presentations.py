"""Visible song recommendations share the Discovery presentation clock."""
import json
from pathlib import Path
import time

import pytest
from playwright.sync_api import expect

from tests.browser.radio_ui_support import radio_ui
from tests.browser_clock_support import discovery_dwell
from tests.home_fixture_support import returning_listener, seed_menu_cards, serve_home_offers
from tests.test_discovery_presentations import discovery_track, presentation
from tests.template_support import web_templates
from yt_playlist.composition import playback_feedback


def wait_feedback(store, *, recording=None, count=None):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if recording is not None and count is not None:
            if presentation(store, recording)['discovery_offered_count'] == count:
                return
        elif not store.playback_feedback.pending():
            return
        time.sleep(0.02)


def reports_recording(response, recording):
    return (response.url.endswith('/discovery/impressions') and response.ok and
            recording in response.request.post_data_json.get('recording_ids', []))


@pytest.fixture(autouse=True)
def presentation_routes(home_pages_only, monkeypatch):
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import discovery

    build = webapp.build_all
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [*build(ctx), discovery.build(ctx)])


def test_mix_card_does_not_present_songs_until_the_playlist_is_opened(
        live_app, store, page, monkeypatch, pytestconfig):
    returning_listener(store, 'mixes')
    offers = seed_menu_cards(store, now=1, prefix='presentation', tracks_per_card=12)
    for offer in offers:
        for track in offer['tracks']:
            track['recording_id'] = store.tracks.recording_for_source(track['video_id'])
    serve_home_offers(monkeypatch, offers)
    page.route('https://**', lambda route: route.abort())
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.clock.install()
    reports = []
    page.on('request', lambda request: reports.append(request.post_data_json)
            if request.url.endswith('/discovery/impressions') else None)
    page.goto(live_app + '/?panel=directions#directions')
    card = page.locator('#gen-fresh')
    tiles = card.locator('.gen-poster-cell')
    expect(tiles).to_have_count(4)
    tiles.first.scroll_into_view_if_needed()
    page.clock.fast_forward(1000)
    expect(card.locator('[data-discovery-recording-id]')).to_have_count(0)
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'mix-card-without-song-impressions.png',
                    full_page=True)

    # Recreating Home must not turn the same unopened artwork into song views.
    page.locator('.tools-btn').click()
    page.clock.run_for(300)
    page.locator('a[href="/discovery"]').first.click()
    expect(page).to_have_url(live_app + '/discovery')
    expect(page.locator('#home')).to_have_count(0)
    page.go_back()
    page.wait_for_load_state('networkidle')
    expect(card).to_be_attached()
    page.wait_for_function('discoveryExposure?.home === document.getElementById("home")')
    expect(tiles).to_have_count(4)
    tiles.first.scroll_into_view_if_needed()
    page.clock.fast_forward(1000)
    page.reload()
    expect(tiles).to_have_count(4)
    tiles.first.scroll_into_view_if_needed()
    page.clock.fast_forward(1000)
    recordings = {track['recording_id'] for track in offers[-1]['tracks']}
    assert not any(recordings.intersection(report.get('recording_ids', [])) for report in reports)
    for recording in recordings:
        assert presentation(store, recording) == {
            'discovery_first_shown': None, 'discovery_last_shown': None, 'discovery_offered_count': 0}

    # Opening the real generated-playlist page exposes named song rows. No
    # playback is started by this check; only visible recommendations count.
    account = store.accounts.upsert_account('main', None, True)
    pid = store.playlists.upsert_playlist(account, 'PLPRESENTATION', 'Fresh mix', 12, 'h', 1)
    store.playlists.mark_generated_playlist('PLPRESENTATION')
    source_ids = store.tracks.track_ids_for_videos([track['video_id'] for track in offers[-1]['tracks']])
    store.playlists.set_playlist_tracks(pid, [source_ids[track['video_id']] for track in offers[-1]['tracks']])
    recording = offers[-1]['tracks'][0]['recording_id']
    with page.expect_response(lambda response: reports_recording(response, recording)):
        page.goto(f'{live_app}/playlist/{pid}')
        row = page.locator(f'#playlist-track-body tr[data-discovery-recording-id="{recording}"]')
        expect(row).to_contain_text(offers[-1]['tracks'][0]['title'])
        row.scroll_into_view_if_needed()
        page.clock.fast_forward(1000)
    wait_feedback(store, recording=recording, count=1)
    assert presentation(store, recording)['discovery_offered_count'] == 1
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'opened-mix-song-impressions.png',
                    full_page=True)
    first = presentation(store, recording)
    with page.expect_response(lambda response: reports_recording(response, recording)):
        page.reload()
        row.scroll_into_view_if_needed()
        page.clock.fast_forward(1000)
    wait_feedback(store)
    assert presentation(store, recording) == first

    second = store.playlists.upsert_playlist(account, 'PLNEXTMIX', 'Another fresh mix', 12, 'h', 1)
    store.playlists.mark_generated_playlist('PLNEXTMIX')
    store.playlists.set_playlist_tracks(second, [source_ids[track['video_id']] for track in offers[-1]['tracks']])
    with page.expect_response(lambda response: reports_recording(response, recording)):
        page.goto(f'{live_app}/playlist/{second}')
        row.scroll_into_view_if_needed()
        page.clock.fast_forward(1000)
    wait_feedback(store, recording=recording, count=2)
    assert presentation(store, recording)['discovery_offered_count'] == 2


def test_on_air_counts_foreground_songs_and_new_stream_previews(radio_ui, store, page, pytestconfig):
    api = radio_ui
    previous_history_key = api.tracks[0]['key']
    for index, track in enumerate(api.tracks):
        key, recording = discovery_track(store, f'presentation-radio-{index}', f'Radio offer {index}')
        track.update(key=key, recording_id=recording)
    # The controlled table must describe the same saved history as status, or
    # the real UI correctly keeps the whole session hidden as still preparing.
    api.playlist = api.playlist.replace(previous_history_key, api.tracks[0]['key'])
    page.clock.install()
    page.evaluate('''tracks => {
      const radio = Alpine.$data(document.querySelector('.radio-home'));
      radio.seeds = tracks;
    }''', api.tracks)
    tile = page.locator('.radio-seed').first
    discovery_dwell(page, tile)
    wait_feedback(store, recording=api.tracks[0]['recording_id'], count=1)
    assert presentation(store, api.tracks[0]['recording_id'])['discovery_offered_count'] == 1
    store.settings.set_setting('radio_seed_offer', json.dumps({'tracks': api.tracks, 'menu_id': 'seeds'}))
    with page.expect_response(lambda response: reports_recording(response, api.tracks[0]['recording_id'])):
        page.reload()
        expect(tile).to_be_visible()
        page.clock.fast_forward(1000)
    wait_feedback(store)
    assert presentation(store, api.tracks[0]['recording_id'])['discovery_offered_count'] == 1

    # An offered song can be inserted while On Air is in a hidden Home tab.
    # Neither that mutation nor the background status poll is a presentation.
    page.get_by_role('tab', name='Mix tapes', exact=True).click()
    expect(page.locator('.radio-home')).to_be_hidden()
    key, recording = discovery_track(store, 'hidden-radio', 'New hidden preview')
    replacement = {**api.tracks[0], 'key': key, 'recording_id': recording, 'title': 'New hidden preview'}
    api.ready['directions'][0]['tracks'] = [replacement]
    api.state = api.ready
    page.evaluate('state => Alpine.$data(document.querySelector(".radio-home")).applyState(state)', api.state)
    page.clock.fast_forward(1500)
    assert presentation(store, recording)['discovery_first_shown'] is None
    with page.expect_response(lambda response: reports_recording(response, recording)):
        page.get_by_role('tab', name='On air', exact=True).click()
        tile = page.locator(f'.radio-proposed-track[data-discovery-recording-id="{recording}"]')
        tile.scroll_into_view_if_needed()
        page.clock.fast_forward(1000)
    wait_feedback(store, recording=recording, count=1)
    assert presentation(store, recording)['discovery_offered_count'] == 1
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'on-air-presentations.png', full_page=True)

    # Reopening unchanged stream previews does not create another offer.
    with page.expect_response(lambda response: reports_recording(response, recording)):
        page.reload()
        expect(tile).to_be_visible()
        tile.scroll_into_view_if_needed()
        page.clock.fast_forward(1000)
    wait_feedback(store, recording=recording, count=1)
    assert presentation(store, recording)['discovery_offered_count'] == 1

    # Replacing this stream is a new recommendation even for the same song;
    # changing the offer ID on a reused row must start a fresh visible dwell.
    # Change the served status too: an ordinary poll must retain the new offer.
    # Freeze the fake clock across the offer/recording replacements so the
    # 750ms dwell cannot fire during Playwright round-trips on a busy runner.
    now = page.evaluate('Date.now() / 1000')
    page.clock.set_fixed_time(now)
    page.clock.pause_at(now)
    page.clock.set_system_time(now)
    reused_row = tile.element_handle()
    reports = []
    page.on('request', lambda request: reports.append(request.post_data_json)
            if request.url.endswith('/discovery/impressions') else None)
    api.state['directions'][0]['id'] = 'replacement-stream'
    page.evaluate('() => Alpine.$data(document.querySelector(".radio-home")).refresh()')
    expect(tile).to_have_attribute('data-discovery-offer', 'on-air-stream:replacement-stream')
    assert tile.evaluate('(tile, previous) => tile === previous', reused_row)
    discovery_dwell(page, tile)
    wait_feedback(store, recording=recording, count=2)
    assert presentation(store, recording)['discovery_offered_count'] == 2
    assert any(report.get('offer_id') == 'on-air-stream:replacement-stream' and
               recording in report.get('recording_ids', []) for report in reports)
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'on-air-replacement-offer.png', full_page=True)

    # Alpine can keep the same keyed row while updating its recording. Its
    # identity change must cancel the previous dwell and observe the new song.
    _, refreshed = discovery_track(store, 'refreshed-radio', 'Refreshed preview')
    api.state['directions'][0]['tracks'][0]['recording_id'] = refreshed
    page.evaluate('() => Alpine.$data(document.querySelector(".radio-home")).refresh()')
    tile = page.locator(f'.radio-proposed-track[data-discovery-recording-id="{refreshed}"]')
    expect(tile).to_be_visible()
    assert tile.evaluate('(tile, previous) => tile === previous', reused_row)
    discovery_dwell(page, tile)
    wait_feedback(store, recording=refreshed, count=1)
    assert presentation(store, refreshed)['discovery_offered_count'] == 1


def test_preparing_on_air_session_does_not_present_its_hidden_songs(
        radio_ui, store, page, pytestconfig, caplog):
    api = radio_ui
    page.get_by_role('tab', name='Mix tapes', exact=True).click()
    expect(page.locator('.radio-home')).to_be_hidden()
    page.clock.install()
    page.clock.fast_forward(1000)
    caplog.set_level('INFO', logger='yt_playlist.controllers.discovery')
    previous_history_key = api.tracks[0]['key']
    for index, track in enumerate(api.tracks):
        key, recording = discovery_track(store, f'preparing-radio-{index}', f'Preparing offer {index}')
        track.update(key=key, recording_id=recording)
    api.playlist = api.playlist.replace(previous_history_key, api.tracks[0]['key'])
    reports = []
    page.on('request', lambda request: reports.append(request.post_data_json)
            if request.url.endswith('/discovery/impressions') and
            request.post_data_json.get('surface') in ('on-air-stream', 'on-air-history') else None)
    api.hold_playlist = True
    api.state = api.ready
    with page.expect_request('**/radio/playlist'):
        page.get_by_role('tab', name='On air', exact=True).click()
        page.clock.run_for(50)
    session = page.locator('.radio-session')
    expect(session).to_have_css('visibility', 'hidden')
    tile = session.locator('.radio-proposed-track').first
    expect(tile).to_be_attached()
    tile.evaluate("tile => tile.scrollIntoView({block: 'center'})")
    page.wait_for_function('tile => discoveryExposure?.visible.has(tile)',
                           arg=tile.element_handle(), polling=20)
    page.clock.fast_forward(1500)
    assert all(presentation(store, track['recording_id'])['discovery_first_shown'] is None
               for track in api.tracks)
    assert reports == []
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'on-air-hidden-preparing.png', full_page=True)
    # Freeze the fake clock before revealing the session so the 750ms dwell
    # cannot fire during Playwright round-trips on a busy runner.
    now = page.evaluate('Date.now() / 1000')
    page.clock.set_fixed_time(now)
    page.clock.pause_at(now)
    page.clock.set_system_time(now)
    api.hold_playlist = False
    for route in api.playlists:
        route.fulfill(content_type='text/html', body=api.playlist)
    page.clock.run_for(50)
    expect(session).to_be_visible()
    tile.scroll_into_view_if_needed()
    discovery_dwell(page, tile)
    recording = int(tile.get_attribute('data-discovery-recording-id'))
    wait_feedback(store, recording=recording, count=1)
    assert presentation(store, recording)['discovery_offered_count'] == 1
    assert any(report['surface'] == 'on-air-stream' and recording in report['recording_ids']
               for report in reports)
    assert 'surface=on-air-stream' in caplog.text
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'on-air-revealed-presentations.png', full_page=True)


def test_played_on_air_history_is_not_another_recommendation(radio_ui, live_app, store, page, pytestconfig):
    api = radio_ui
    page.clock.install()
    for index, track in enumerate(api.tracks):
        key, recording = discovery_track(store, f'history-radio-{index}', f'History song {index}')
        track.update(key=key, recording_id=recording, video_id=f'history-radio-{index}', title=f'History song {index}')
    heard = api.tracks[0]
    account = store.accounts.get_master_account()
    store.history.record_play_event(account.id, heard['key'], heard['video_id'], 100,
                                    context_choice=True, playlist_ytm_id='on-air')
    api.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
        session=api.ready, tracks=api.tracks)
    api.state = api.ready
    row = page.locator('.radio-history tr').first
    expect(row).to_be_visible()
    row.scroll_into_view_if_needed()
    page.clock.fast_forward(1500)
    assert row.get_attribute('data-discovery-kind') is None
    assert presentation(store, heard['recording_id'])['discovery_offered_count'] == 0
    page.reload()
    expect(row).to_be_visible()
    page.clock.fast_forward(1500)
    assert presentation(store, heard['recording_id'])['discovery_offered_count'] == 0

    page.goto(live_app + '/discovery')
    shown = page.locator(f'.discovery-track-table tr[data-recording-id="{heard["recording_id"]}"]')
    expect(shown).to_have_attribute('data-plays', '1')
    expect(shown).to_have_attribute('data-shown', '0')
    expect(shown.locator('td').nth(7)).to_have_text('1')
    expect(shown.locator('td').nth(8)).to_have_text('0')
    page.screenshot(path=Path(pytestconfig.getoption('--output')) / 'discovery-plays-without-extra-show.png', full_page=True)
