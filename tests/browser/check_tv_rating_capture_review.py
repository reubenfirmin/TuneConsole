"""Independent ordinary TV launch and shared-heart capture acceptance."""
import json
from pathlib import Path

from playwright.sync_api import expect

from tests.browser.test_tv_browser import tv_ui  # noqa: F401
from tests.home_fixture_support import browser_store as store  # noqa: F401
from tests.test_rating_capture import eventually


def test_visible_tv_launch_captures_heart_and_skull_without_diagnostics(page, live_app, tv_ui, store):
    held = []
    page.set_viewport_size({'width': 1920, 'height': 1080})
    page.goto(live_app + '/')
    page.get_by_role('tab', name='TV', exact=True).click()
    page.get_by_role('button', name='Play TV', exact=True).click()
    expect(page.locator('.tv-player iframe')).to_be_visible()
    page.wait_for_function('window.tvPlaybackControls?.active() && window.tvPlayer.id === "visual00000"')
    controls = page.locator('.global-now-playing')
    expect(controls.locator('.hs-now-title')).to_have_text('Prepared 0 (Visualizer)')
    heart = controls.get_by_role('button', name='Like', exact=True)
    expect(heart).to_be_enabled()

    def hold(route):
        if route.request.method == 'POST':
            held.append(route)
        else:
            route.continue_()

    page.route('**/now-playing/rate', hold)
    page.route('**/track/recording/*/rating', hold)
    heart.click()
    expect(heart).to_have_attribute('aria-pressed', 'true')
    page.wait_for_function("JSON.parse(localStorage.getItem('tuneconsole-rating-captures')).length === 1")
    journal = page.evaluate("JSON.parse(localStorage.getItem('tuneconsole-rating-captures'))")
    assert journal[0]['videoId'] == 'visual00000' and journal[0]['likeStatus'] == 'LIKE'
    expect(controls).not_to_contain_text('Rating not confirmed')
    expect(controls.locator('[role=alert], [role=status]')).to_have_count(0)
    page.screenshot(path='/tmp/tuneconsole-root-review-2161-tv-heart-held.png', full_page=True)
    page.wait_for_function('window.tvPlayer.id === "visual00000"')
    assert len(held) == 1
    captured = held.pop()
    response = captured.fetch()
    assert response.status == 200 and response.json() == {'ok': True}
    captured.fulfill(response=response)
    page.unroute('**/now-playing/rate')
    page.unroute('**/track/recording/*/rating')
    # A fresh shared backend read must agree before the second choice.
    recording = store.tracks.recording_for_source('visual00000')
    assert recording
    eventually(lambda: store.tracks.repository.recording_rating_status(recording) == 'LIKE')
    page.evaluate('window.dispatchEvent(new Event("pageshow"))')
    page.wait_for_function("JSON.parse(localStorage.getItem('tuneconsole-rating-captures')).length === 0")
    expect(heart).to_have_attribute('aria-pressed', 'true')
    controls.get_by_role('button', name='Dislike and skip', exact=True).click()
    page.wait_for_function('window.tvPlayer.id === "visual00001"')
    eventually(lambda: store.tracks.repository.recording_rating_status(recording) == 'DISLIKE')
    expect(controls.locator('.hs-now-title')).to_have_text('Prepared 1 (Visualizer)')
    expect(controls.get_by_role('button', name='Like', exact=True)).to_have_attribute('aria-pressed', 'false')
    expect(controls.locator('.hs-skull')).to_have_attribute('aria-pressed', 'false')
    page.screenshot(path='/tmp/tuneconsole-root-review-2161-tv-after-skip.png', full_page=True)
    Path('/tmp/tuneconsole-root-review-2161-tv-rating.json').write_text(json.dumps({
        'entry': 'Home, TV tab, Play TV, shared heart, shared skull',
        'journal': journal, 'recording': recording,
        'saved_status': store.tracks.repository.recording_rating_status(recording),
        'served_next_video': page.evaluate('window.tvPlayer.id'),
        'controlled': 'Synthetic prepared pool, artwork, remote client and YouTube iframe; real HTTP capture and SQL',
    }, indent=2) + '\n')
