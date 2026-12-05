"""A selected stream must take effect before the next maintenance observation."""
import json
import re
from pathlib import Path
from threading import Event

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401
from tests.browser.test_radio_stream_queue_sync_browser import NATIVE_QUEUE
from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('dispatch_lost', [False, True], ids=['queue-intent-delivered', 'queue-intent-lost'])
def test_selected_stream_and_actual_output_reconcile_without_a_handshake(
        installed_bridge, monkeypatch, pytestconfig, dispatch_lost):
    h = installed_bridge
    ctx, remote = h.app.state.ctx, MirrorClient()
    radio = ctx.radio
    returning_listener(h.store, 'radio')
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: remote})
    for index in range(8):
        h.store.tracks.upsert_track(f'boundary{index:04d}', f'Song {index}', f'Artist {index}',
                                    duration_s=180, available=True)
    rows = {row['video_id']: row for row in h.store.radio_catalog.starter_library_tracks(600)}
    following = iter(rows[f'boundary{index:04d}'] for index in range(1, 8))
    monkeypatch.setattr(radio.policy, 'next_track', lambda view: next(
        (row for row in following if row['key'] not in {saved['key'] for saved in view.selected}), None))
    started = radio.start(recording_key=rows['boundary0000']['key'])
    assert radio.recording_transition(started['episode_id'], started['entries'][0]['occurrenceId'])['ok']
    assert radio.work.wait(10)
    h.eventually(lambda: not radio.session.directions_worker_active)
    monkeypatch.setattr(radio.recordings, 'schedule_directions', lambda _: None)
    slot, branch = next((slot, branch) for slot, branch in enumerate(radio.session.directions.slots)
                        if branch and slot != radio.session.directions.active)
    branch['tracks'] = [rows[f'boundary{index:04d}'] for index in range(3, 8)]
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    page.set_viewport_size({'width': 1600, 'height': 1100})
    page.goto(base + '/#radio')
    music = _music(h, '?playing=true&v=prior')
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")

    def native_player(route):
        ids = [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']]
        native = NATIVE_QUEUE.replace('__INITIAL_QUEUE__', json.dumps(ids)).replace('__HOLD_REFRESH__', 'false')
        route.fulfill(content_type='text/html', body=primary + native)

    music.route('https://music.youtube.com/watch?*', native_player)
    music.route('https://music.youtube.com/fixture-playlist', lambda route: route.fulfill(json=[
        item['videoId'] for item in remote.playlists['PL_MIRROR_1']['tracks']]))
    page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
    music.wait_for_url('**/watch?v=boundary0000&list=PL_MIRROR_1&index=0&tcPlayback=*', timeout=20000)
    music.wait_for_function('window.fixture && window.__tcNowPoller')
    _sample(h, music)
    page.wait_for_function('window.playbackController.state()?.paused === false')
    h.eventually(lambda: radio.session.position == 0 and radio.session.monitoring)
    music.evaluate('''async () => {
        const video = document.querySelector('video');
        video.src = URL.createObjectURL(await (await fetch(video.currentSrc)).blob());
        await video.play(); video.currentTime = 10;
        window.addEventListener('ended', () => { fixture.reviewBoundary = true; }, true);
    }''')
    entered, release = Event(), Event()
    synchronize = radio._sync_recording_queue

    def delayed_observation(session):
        entered.set()
        if not release.wait(30):
            raise TimeoutError('Review did not release maintenance observation')
        return synchronize(session)

    monkeypatch.setattr(radio, '_sync_recording_queue', delayed_observation)
    radio.session.wake.set()
    artifacts = Path(pytestconfig.getoption('--output'))
    artifacts.mkdir(parents=True, exist_ok=True)
    try:
        h.eventually(entered.is_set)
        original = h.store.playlists.device_playlist(started['local_id'])
        dispatch, failures = radio.playback.dispatch, []

        def send_update(request):
            if dispatch_lost:
                failures.append('Controlled lost queue-update dispatch')
                return False
            return dispatch(request)

        monkeypatch.setattr(radio.playback, 'dispatch', send_update)
        with page.expect_response(lambda response: re.search(r'/radio/select$', response.url)) as receipt:
            page.locator(f'.radio-direction[data-slot="{slot}"] .radio-direction-heading').click()
        selection = receipt.value.json()
        assert selection['ok'], 'A missing extension receipt cannot veto a choice'
        if dispatch_lost:
            assert len(failures) == 1
        h.eventually(lambda: radio.session.directions.active == slot)
        expect(page.locator(f'.radio-direction[data-slot="{slot}"]')).to_have_class(
            re.compile(r'\bis-active\b'))
        saved = h.store.playlists.device_playlist(started['local_id'])
        assert saved['entries'][1]['identity_key'] == rows['boundary0003']['key']
        assert music.evaluate('fixture.videoId') == 'boundary0000'
        music.evaluate('''() => {
            const video = document.querySelector('video');
            video.loop = false; video.currentTime = video.duration - .15;
        }''')
        music.wait_for_function('fixture.reviewBoundary')
        if music.evaluate("['boundary0001', 'boundary0002'].includes(fixture.videoId)"):
            music.wait_for_function('''() => {
                const video = document.querySelector('video');
                return !video.paused && video.readyState >= 2 && video.currentTime > .05;
            }''')
        output = music.evaluate('''() => {
            const video = document.querySelector('video');
            return {video: fixture.videoId, paused: video.paused, time: video.currentTime,
                    ready: video.readyState, ended: video.ended};
        }''')
        if dispatch_lost:
            # #2033's current owner direction supersedes the old hold-ACK gate.
            # The heard old successor is reality and must enter the saved queue
            # while provider maintenance is still delayed.
            assert output['video'] == 'boundary0001'
            _sample(h, music)
            h.eventually(lambda: radio.session.position == 1)
            expect(page.locator('.hs-now-title')).to_have_text('Song 1')
            expect(page.locator('tr.radio-playing')).to_have_attribute(
                'data-recording-key', rows['boundary0001']['key'])
            saved = h.store.playlists.device_playlist(started['local_id'])
            assert saved['entries'][1]['id'] == original['entries'][1]['id']
            assert saved['entries'][2]['identity_key'] == rows['boundary0003']['key']
        capture = 'stream-before-maintenance' + ('-lost-dispatch' if dispatch_lost else '')
        page.screenshot(path=artifacts / f'{capture}.png', full_page=True)
        (artifacts / f'{capture}.json').write_text(json.dumps({
            'saved': saved['entries'], 'actual_output': output,
            'observer_still_delayed': not release.is_set(), 'selected_slot': slot,
            'selection_ok': selection['ok'], 'dispatch_failures': failures,
        }, indent=2))
        if not dispatch_lost:
            assert output['video'] in {'boundary0000', 'boundary0003'}, \
                'The companion did not apply the delivered queue intent'
    finally:
        release.set()
