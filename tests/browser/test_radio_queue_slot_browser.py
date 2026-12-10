"""Rendered app queue rotation without any provider playback feedback."""
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.browser.radio_ui_support import radio_ui


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('viewport', [(1440, 1000), (1920, 1080)], ids=['desktop', 'tv'])
def test_seed_and_stream_click_rotate_app_slots_without_youtube_feedback(page, radio_ui, output_path, viewport):
    api = radio_ui
    page.set_viewport_size({'width': viewport[0], 'height': viewport[1]})
    rotations, selections, paths = [], [], []
    page.on('request', lambda request: paths.append(urlsplit(request.url).path))
    page.route('**/bridge/status', lambda route: route.fulfill(json={'connected': True, 'now_playing': None}))
    page.route('**/bridge/track-end', lambda route: pytest.fail('Pure YouTube queue started a completion monitor'))
    page.route('**/now-playing/toggle?*', lambda route: route.fulfill(json={'ok': True}))

    def rotate(route):
        rotations.append(route.request.post_data_json)
        route.fulfill(json={'ok': True})

    page.route('**/radio/rotate', rotate)
    page.evaluate('''() => {
      window.queueSlots = [];
      window.addEventListener('queue-playing-slot', event => queueSlots.push(event.detail.entry));
    }''')
    assert page.evaluate('!!window.radioQueueAdapter'), 'ordinary Home must load the domain adapter'
    assert page.evaluate('!!window.playlistQueueAdapter'), 'ordinary Home must preserve playlist maintenance'
    expect(page.locator('.radio-seeds')).to_be_visible()
    seed = page.locator('.radio-seed').first
    seed.hover()
    # The pending player is published before session preparation is sent.
    # Wait for that independent request rather than assume both share a tick.
    with page.expect_request('**/radio/start'):
        seed.locator('.radio-seed-start').click()
    page.wait_for_function('window.playbackController.state()?.starting === true')
    expect(page.get_by_role('status', name='Starting radio')).to_be_visible()
    assert len(api.plays) == len(api.starts) == 1

    api.state = {**api.ready, 'menu_id': 'queue-slot-menu'}
    api.starts.pop().fulfill(json={'ok': True, **api.state})
    page.wait_for_function('window.queueSlots.some(entry => entry?.occurrenceId === 1)')
    expect(page.locator('.radio-session')).to_be_visible()
    expect(page.get_by_role('status', name='Starting radio')).to_be_hidden()
    expect(page.locator('.radio-seeds')).to_be_hidden()
    assert rotations == [{'episode_id': 'test-radio-episode', 'occurrence_id': 1}]
    assert page.evaluate('window.playbackController.state().starting') is True
    assert page.evaluate('window.playbackStatus.snapshot.now_playing') is None
    destination = Path(output_path)
    destination.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=destination / f'queue-slot-seed-{viewport[0]}.png', full_page=True)

    # Pause publishes the same logical slot. It must not be mistaken for a
    # rotation or require an extension acknowledgement to finish the control.
    page.evaluate('() => window.playbackController.command("pause")')
    assert rotations == [{'episode_id': 'test-radio-episode', 'occurrence_id': 1}]
    selected = {**api.entry(api.tracks[1]), 'playlistId': 1, 'occurrenceId': 2,
                'radio': {'episode_id': 'test-radio-episode'}}
    page.route('**/playback/playlist/**', lambda route: route.fulfill(json={'entry': selected}))

    def choose(route):
        selections.append(route.request.post_data_json)
        api.state = {**api.state, 'position': 1, 'history_count': 2, 'entries': [selected]}
        api.playlist = api.playlist.replace('</tbody>',
            '<tr data-vid="radio1" data-recording-key="' + api.tracks[1]['key'] +
            '"><td>Night frequency 2</td></tr></tbody>')
        route.fulfill(json={'ok': True, **api.state})

    page.route('**/radio/select', choose)
    proposed = page.locator('.radio-proposed-art').first
    expect(proposed).to_be_visible()
    with page.expect_response('**/play'):
        proposed.click()
    page.wait_for_function('window.playbackController.state()?.entry.occurrenceId === 2')
    page.wait_for_function('window.queueSlots.some(entry => entry?.occurrenceId === 2)')
    assert len(selections) == 1 and selections[0]['recording_key'] == api.tracks[1]['key']
    assert rotations == [{'episode_id': 'test-radio-episode', 'occurrence_id': 1},
                         {'episode_id': 'test-radio-episode', 'occurrence_id': 2}]
    assert len(api.plays) == 2, 'only the two explicit app selections dispatch Play'
    assert '/radio/playing' not in paths and '/radio/continue' not in paths
    assert '/bridge/track-end' not in paths
    assert '/playlists/playing-slot' not in paths, 'On Air slots belong only to their domain adapter'
    expect(page.locator('.radio-session')).to_be_visible()
    expect(page.locator('.radio-seeds')).to_be_hidden()
    page.screenshot(path=destination / f'queue-slot-selected-{viewport[0]}.png', full_page=True)
    (destination / f'queue-slot-{viewport[0]}.json').write_text(json.dumps({
        'viewport': viewport, 'transport': 'controlled HTTP, no YouTube observations or replies',
        'rotations': rotations, 'selections': selections, 'plays': api.plays,
        'slots': page.evaluate('queueSlots'), 'paths': paths,
        'state': page.evaluate('window.playbackController.state()'),
    }, indent=2))
    page.evaluate('window.playbackController.stop()')
