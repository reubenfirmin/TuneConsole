"""Independent check of the owner's square song-thumbnail requirement in previews."""
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.test_generated_launch_browser import (
    generated_board_app,
    generated_board_template,
    generation_app,
)


def _settle_preview(page, card):
    expect(card.locator('.gen-play')).to_be_focused()
    page.evaluate('''async () => {
        await document.fonts.ready;
        await Promise.all(document.getAnimations().filter(animation =>
            Number.isFinite(animation.effect.getComputedTiming().endTime)
        ).map(animation => animation.finished.catch(() => {})));
        await new Promise(requestAnimationFrame);
    }''')


@pytest.mark.browser
@pytest.mark.parametrize('generation_app', ['board'], indirect=True)
@pytest.mark.parametrize('viewport', [(1280, 720), (1440, 1000), (1920, 1080)])
def test_mix_preview_song_artwork_is_square(generation_app, page, output_path, viewport):
    page.set_viewport_size(dict(zip(('width', 'height'), viewport)))
    page.route('https://i.ytimg.com/**', lambda route: route.abort())
    card = page.locator('#gen-wheelhouse')
    offered = card.locator('[data-tracks]').evaluate('node => JSON.parse(node.dataset.tracks)')
    assert offered
    card.locator('.gen-theme').click()
    expect(card.locator('.gen-focus')).to_be_visible()
    expect(card.locator('.gen-title')).to_have_text([track['title'] for track in offered])
    _settle_preview(page, card)
    artwork = card.locator('.gen-th').evaluate_all('''nodes => nodes.map(node => {
        const rect = node.getBoundingClientRect();
        const row = node.closest('.gen-row').getBoundingClientRect();
        return {width: rect.width, height: rect.height, row_height: row.height};
    })''')
    destination = Path(output_path)
    destination.mkdir(parents=True, exist_ok=True)
    (destination / 'preview-thumbnail-sizes.json').write_text(json.dumps({
        'viewport': viewport, 'offered_tracks': len(offered), 'artwork': artwork,
        'entry': 'Home > Mix tapes > description > existing preview',
        'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        'image_state': 'Unavailable remote image; existing fallback state',
    }, indent=2))
    page.screenshot(path=destination / 'preview-thumbnail-shape.png', full_page=True)
    assert len(artwork) == len(offered)
    assert all(item['width'] > 0 and abs(item['width'] - item['height']) < 1
               for item in artwork), artwork
    assert all(item['row_height'] >= item['height'] for item in artwork), artwork


@pytest.mark.browser
@pytest.mark.parametrize('generation_app', ['board'], indirect=True)
def test_mix_preview_thumbnail_plays_its_recording_without_saving_mix(generation_app, page, output_path):
    base, provider, bridge, frames = generation_app
    page.set_viewport_size({'width': 1280, 'height': 720})
    card = page.locator('#gen-wheelhouse')
    offered = card.locator('[data-tracks]').evaluate('node => JSON.parse(node.dataset.tracks)')
    card.locator('.gen-theme').click()
    expect(card.locator('.gen-focus')).to_be_visible()
    _settle_preview(page, card)
    row = card.locator('.gen-row').nth(1)
    artwork = row.locator('.entity-thumbnail[data-thumbnail-kind="track"]')
    # Remote images are unavailable in this fixture: its square fallback must
    # still expose the ordinary hover and keyboard playback control.
    expect(artwork.locator('.entity-thumbnail-placeholder')).to_be_visible()
    play = artwork.get_by_role('button', name='Play ' + offered[1]['title'], exact=True)
    artwork.hover()
    expect(play).to_have_css('opacity', '1')
    play.focus()
    expect(play).to_be_focused()
    page.screenshot(path=Path(output_path) / 'preview-thumbnail-play.png', full_page=True)
    with page.expect_request('**/api/music/play') as request, page.expect_response('**/api/music/play') as response:
        play.press('Enter')
    assert request.value.post_data_json == {'kind': 'track', 'id': offered[1]['recording_id']}
    assert response.value.json()['status'] == 'playing'
    page.wait_for_function('''recording => {
        const state = window.playbackController.state();
        return state?.entry.recordingId === recording && !state.starting && !state.paused && !state.failed;
    }''', arg=offered[1]['recording_id'])
    assert bridge.now_playing['video_id'] == offered[1]['video_id']
    assert len(frames) == 1 and not provider.created
    assert page.url == base + '/'
    expect(card.locator('.gen-focus')).to_be_visible()
    expect(card.locator('.gen-title')).to_have_text([track['title'] for track in offered])
