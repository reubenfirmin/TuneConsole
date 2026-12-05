"""Independent checks of confirmed recording hearts across page boundaries."""
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.test_song_actions_browser import song_app  # noqa: F401
from yt_playlist.library.ratings import record_observations


pytestmark = pytest.mark.browser


def _paused_player(page, app, recording):
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(f"{app['base']}/playlist/{app['source']}")
    with page.expect_response(lambda response: response.url.endswith(f'/recording/{recording}/rating')):
        page.evaluate('''entry => window.dispatchEvent(new CustomEvent('playback-state', {
          detail: {entry, paused: true}
        }))''', {'recordingId': recording, 'videoId': 'owned-song',
                'title': 'Owned Song', 'artist': 'Artist & Friends'})
    page.evaluate('window.reviewOriginalPlayer = document.querySelector(".global-now-playing")')


@pytest.mark.parametrize('initial', ['INDIFFERENT', 'LIKE'])
def test_navigation_uses_the_confirmed_rating_after_another_page_changes_it(song_app, page, request, initial):
    """Fresh Track HTML must not be replaced by an older persistent player cache."""
    store = song_app['store']
    recording = store.tracks.recording_for_source('owned-song')
    record_observations(store, song_app['main_id'], {'owned-song': initial}, source='api', now=10)
    _paused_player(page, song_app, recording)
    player = page.locator('.global-now-playing .hs-heart')
    expect(player).to_have_attribute('aria-pressed', str(initial == 'LIKE').lower())
    other = page.context.new_page()
    try:
        # A second ordinary application page performs the actual existing action.
        # This models a confirmed change absent from the first document's cache.
        other.goto(f"{song_app['base']}/playlist/{song_app['source']}")
        other.locator('tr.srow[data-vid="owned-song"] .ptitle').click()
        with other.expect_response(lambda response: response.url.endswith('/rating')
                                   and response.request.method == 'POST') as mutation:
            other.locator('.track-heart').click()
        assert mutation.value.ok and mutation.value.json()['ok']
        expected_status = 'INDIFFERENT' if initial == 'LIKE' else 'LIKE'
        expected_pressed = str(expected_status == 'LIKE').lower()
        expect(other.locator('.track-heart')).to_have_attribute('aria-pressed', expected_pressed)
        assert store.tracks.recording_rating_status(recording) == expected_status
        with page.expect_response(lambda response: response.url.endswith(f'/track/recording/{recording}')) as incoming:
            page.locator('.global-now-playing .hs-now-title').click()
        expect(page.locator('h1')).to_have_text('Owned Song')
        expect(page.locator('#app-page')).not_to_have_attribute('aria-busy', 'true')
        evidence = {
            'initial_status': initial, 'confirmed_status': expected_status,
            'recording_id': recording, 'incoming_track_html': incoming.value.text(),
            'header_pressed': page.locator('.track-heart').get_attribute('aria-pressed'),
            'version_pressed': page.locator('#track-variants .like-btn').get_attribute('aria-pressed'),
            'player_pressed': player.get_attribute('aria-pressed'),
            'player_preserved': page.evaluate('window.reviewOriginalPlayer === document.querySelector(".global-now-playing")'),
            'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
            'browser_version': page.context.browser.version,
        }
        output = Path(request.config.getoption('output'))
        output.mkdir(parents=True, exist_ok=True)
        (output / f'confirmed-navigation-{initial}.json').write_text(json.dumps(evidence, indent=2))
        page.screenshot(path=output / f'confirmed-navigation-{initial}.png', full_page=True)
        expect(page.locator('.track-heart')).to_have_attribute('aria-pressed', expected_pressed)
        expect(page.locator('#track-variants .like-btn')).to_have_attribute('aria-pressed', expected_pressed)
        expect(player).to_have_attribute('aria-pressed', expected_pressed)
        assert evidence['player_preserved']
    finally:
        other.close()


def test_page_mount_does_not_copy_the_players_heart_to_a_different_recording(song_app, page):
    store = song_app['store']
    recording = store.tracks.recording_for_source('owned-song')
    store.tracks.upsert_track('other-version', 'Owned Song (Alternate Version)', 'Artist & Friends', duration_s=240)
    other = store.tracks.recording_for_source('other-version')
    assert other != recording
    record_observations(store, song_app['main_id'], {'owned-song': 'LIKE'}, source='api', now=10)
    _paused_player(page, song_app, recording)
    expect(page.locator('.global-now-playing .hs-heart')).to_have_attribute('aria-pressed', 'true')
    page.evaluate('url => window.navigation.navigate(url)', f'/track/recording/{other}')
    expect(page.locator('h1')).to_have_text('Owned Song (Alternate Version)')
    expect(page.locator('.track-heart')).to_have_attribute('aria-pressed', 'false')
    expect(page.locator('#track-variants .like-btn')).to_have_attribute('aria-pressed', 'false')
    expect(page.locator('.global-now-playing .hs-heart')).to_have_attribute('aria-pressed', 'true')
    assert store.tracks.recording_rating_status(other) == 'INDIFFERENT'
