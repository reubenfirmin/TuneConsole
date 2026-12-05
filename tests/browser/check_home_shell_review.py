"""Switch away from an initially deferred panel and return through normal tabs."""
import json

import pytest
from playwright.sync_api import expect

from tests.home_fixture_support import browser_store as store, returning_listener
from tests.onboarding_support import publish_live_mix_inputs, publish_personal_album


pytestmark = pytest.mark.browser


def test_switching_tabs_cancels_initial_mix_and_return_loads_current_content(
        store, home_pages_only, page, request, record_property):
    publish_live_mix_inputs(store, now=1)
    publish_personal_album(store, now=1, count=2)
    returning_listener(store, 'mixes', now=1)
    store.settings.set_setting('home_format', 'mixes')
    base = request.getfixturevalue('live_app')
    held, errors, requested = [], [], []
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('request', lambda event: requested.append(event.url)
            if 'fragment=1' in event.url else None)
    page.route('https://**', lambda route: route.abort())
    pattern = '**/*panel=directions&fragment=1'
    page.route(pattern, lambda route: held.append(route))
    page.goto(base + '/')
    mixes = page.get_by_role('tab', name='Mix tapes', exact=True)
    albums = page.get_by_role('tab', name='Long play', exact=True)
    expect(page.locator('[data-home-skeleton]')).to_be_visible()
    assert len(held) == 1
    first = held[0].request.url
    with page.expect_event('requestfailed', predicate=lambda event: event.url == first):
        albums.click()
    expect(albums).to_have_attribute('aria-selected', 'true')
    expect(page.locator('[data-dash="album-choices"] .album-choice').first).to_be_visible()
    assert len([url for url in requested if 'panel=directions&' in url]) == 1
    assert len([url for url in requested if 'panel=album-choices&' in url]) == 1
    assert page.locator('[data-dash="directions"] .gen-card-body').count() == 0
    page.unroute(pattern)
    mixes.click()
    expect(mixes).to_have_attribute('aria-selected', 'true')
    cards = page.locator('[data-dash="directions"] .gen-card-body[data-tracks]')
    expect(cards).to_have_count(4)
    assert all(json.loads(card.get_attribute('data-tracks')) for card in cards.all())
    assert len([url for url in requested if 'panel=directions&' in url]) == 2
    assert not errors
    record_property('tab_switch', json.dumps({
        'initial_fragment': 'canceled', 'album_fragment': 'visible',
        'mix_return': 'four populated cards', 'requests': requested,
        'provider': 'controlled', 'page_errors': errors,
    }))


def test_playlist_header_keeps_its_radio_launch_through_deferred_home(
        store, home_pages_only, page, request, record_property):
    returning_listener(store, 'radio', 'mixes', now=1)
    account = store.accounts.upsert_account('main', None, True)
    store.playlists.upsert_playlist(account, 'DECOY', 'Other playlist', 0, 'h', 1)
    playlist = store.playlists.upsert_playlist(account, 'SOURCE', 'Night drive', 2, 'h', 1)
    source_ids = [store.tracks.upsert_track(video, title, 'Artist', '', 200, 1)
                  for video, title in [('second', 'Second song'), ('first', 'First song')]]
    store.playlists.set_playlist_tracks(playlist, source_ids)
    base = request.getfixturevalue('live_app')
    pending, starts, errors = [], [], []
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.route('https://**', lambda route: route.abort())
    page.route('**/*panel=radio&fragment=1&radio_playlist=*', lambda route: pending.append(route))

    def capture_start(route):
        starts.append(route.request.post_data_json)
        # Stop at the audio boundary: this test owns the ordinary launch handoff,
        # not a provider session or playback acceptance.
        route.fulfill(json={'ok': False, 'reason': 'controlled_audio_boundary'})

    page.route('**/radio/start', capture_start)
    page.goto(f'{base}/playlist/{playlist}')
    link = page.get_by_role('link', name='Start radio from this playlist', exact=True)
    expect(link).to_be_visible()
    with page.expect_request(lambda event: 'panel=radio&fragment=1' in event.url):
        link.click()
    expect(page.locator('[data-home-skeleton]')).to_be_visible()
    assert len(pending) == 1 and not starts
    assert f'radio_playlist={playlist}' in pending[0].request.url
    with page.expect_request('**/radio/start'):
        pending[0].continue_()
    bootstrap = page.locator('.radio-home').get_attribute('x-data')
    launch = json.loads(bootstrap.removeprefix('radioHome(').removesuffix(')'))['launchPlaylist']
    assert launch['id'] == playlist and launch['title'] == 'Night drive'
    assert [track['video_id'] for track in launch['tracks']] == ['second', 'first']
    expect(page.locator('[data-home-skeleton]')).to_have_count(0)
    assert len(starts) == 1 and starts[0]['playlist_id'] == playlist
    assert starts[0]['launch_id'] and not errors
    record_property('playlist_radio_handoff', json.dumps({
        'playlist': playlist, 'title': launch['title'],
        'ordered_videos': [track['video_id'] for track in launch['tracks']],
        'fragment': pending[0].request.url, 'start': starts[0],
        'audio': 'controlled boundary; no playback claim', 'page_errors': errors,
    }))
