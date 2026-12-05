"""Opt-in review: a selected stream owns the next song across a pending edit."""
import hashlib
import json
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit

import pytest

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401
from tests.browser.test_radio_stream_queue_sync_browser import NATIVE_QUEUE
from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient


pytestmark = pytest.mark.browser


class PendingMirror(MirrorClient):
    def __init__(self):
        super().__init__()
        self.hold = False
        self.entered = threading.Event()
        self.release = threading.Event()
        self.boundaries = []

    def add_playlist_items(self, identity, videos, *, duplicates=False):
        if self.hold:
            self.boundaries.append({'event': 'provider_append_entered', 'at': time.monotonic(),
                                    'videos': list(videos)})
            self.entered.set()
            self.release.wait()
            self.boundaries.append({'event': 'provider_append_released', 'at': time.monotonic()})
        return super().add_playlist_items(identity, videos, duplicates=duplicates)


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_selected_stream_supplies_first_media_successor_while_provider_edit_is_pending(
        installed_bridge, monkeypatch, pytestconfig):
    h = installed_bridge
    ctx, radio = h.app.state.ctx, h.app.state.ctx.radio
    artifacts = Path(pytestconfig.getoption('--output'))
    artifacts.mkdir(parents=True, exist_ok=True)
    remote = PendingMirror()
    returning_listener(h.store, 'radio')
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: remote})
    for index in range(8):
        h.store.tracks.upsert_track(f'switch{index:04d}', f'Song {index}', f'Artist {index}',
                                    duration_s=180, available=True)
    rows = {row['video_id']: row for row in h.store.radio_catalog.starter_library_tracks(600)}
    following = iter(rows[f'switch{index:04d}'] for index in range(1, 8))
    monkeypatch.setattr(radio.policy, 'next_track', lambda _: next(following, None))
    page = music = None
    evidence = {'expected_successor': 'switch0003', 'provider': remote.boundaries,
                'base_head': 'b6754578293a3823f6f5ae500c7f79e2218f6bfa',
                'source_sha256': {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in (Path('extension/radio_session.js'),
                                 Path('src/yt_playlist/web/radio_session.py'))}}
    try:
        started = radio.start(recording_key=rows['switch0000']['key'])
        assert radio.work.wait(10)
        monkeypatch.setattr(radio.recordings, 'schedule_directions', lambda _: None)
        slot, branch = next((slot, branch) for slot, branch in enumerate(radio.session.directions.slots)
                            if branch and slot != radio.session.directions.active)
        branch['tracks'] = [rows[f'switch{index:04d}'] for index in range(3, 8)]
        base = h.worker.evaluate('TC_CONFIG.appOrigin')
        page = h.context.new_page()
        page.set_viewport_size({'width': 1600, 'height': 1100})
        page.goto(base + '/#radio')
        music = _music(h, '?playing=true&v=prior')
        primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
            "params.get('brand') || 'brand-A'", "params.get('brand') || ''")

        def native_player(route):
            queue = [item['videoId'] for item in remote.playlists['PL_MIRROR_1']['tracks']]
            script = NATIVE_QUEUE.replace('__INITIAL_QUEUE__', json.dumps(queue)).replace(
                '__HOLD_REFRESH__', 'false')
            # Read-only instrumentation at the top of the event capture path
            # observes real completion even if the companion handles the end.
            script = script.replace('fixture.retained = fixture;', '''
              fixture.retained = fixture;
              fixture.boundaryReached = false;
              fixture.playingIds = [];
              window.addEventListener('ended', () => { fixture.boundaryReached = true; }, true);
              document.querySelector('video').addEventListener('playing', () => {
                fixture.playingIds.push(fixture.videoId);
              });
            ''')
            route.fulfill(content_type='text/html', body=primary + script)

        music.route('https://music.youtube.com/watch?*', native_player)
        music.route('https://music.youtube.com/fixture-playlist', lambda route: route.fulfill(json=[
            item['videoId'] for item in remote.playlists['PL_MIRROR_1']['tracks']]))
        page.evaluate('entries => { void window.playbackController.play(entries); }', started['entries'])
        music.wait_for_url('**/watch?v=switch0000&list=PL_MIRROR_1&index=0&tcPlayback=*', timeout=20000)
        music.wait_for_function('window.fixture && window.__tcNowPoller')
        _sample(h, music)
        page.wait_for_function('window.playbackController.state()?.paused === false')
        h.eventually(lambda: radio.session.position == 0 and radio.session.monitoring)
        music.wait_for_function('window.__tcRadioSession?.inspect().native.available', timeout=15000)
        music.evaluate('''async () => {
          const video = document.querySelector('video');
          video.src = URL.createObjectURL(await (await fetch(video.currentSrc)).blob());
          await video.play(); video.currentTime = 10;
        }''')
        _sample(h, music)
        page.screenshot(path=artifacts / 'before-stream-choice.png', full_page=True)
        remote.hold = True
        with page.expect_response(lambda response: response.request.method == 'POST'
                                  and urlsplit(response.url).path == '/radio/select') as selection:
            page.locator(f'.radio-direction[data-slot="{slot}"] .radio-direction-heading').click()
        response = selection.value
        evidence['selection_ack'] = {'status': response.status, 'ok': response.json().get('ok'),
                                     'at': time.monotonic()}
        assert evidence['selection_ack']['status'] == 200 and evidence['selection_ack']['ok']
        h.eventually(lambda: radio.session.directions.active == slot)
        h.eventually(remote.entered.is_set, timeout=15)
        evidence['selected_saved_videos'] = [track['video_id'] for track in radio.session.tracks]
        mirror = h.store.playlists.mirror_state(started['local_id'])
        evidence['mirror_before_end'] = {key: mirror[key] for key in
            ('local_revision', 'mirror_baseline', 'mirror_attempt', 'provider_playlist_id')}
        evidence['before_end'] = music.evaluate('''() => ({
          video: fixture.videoId, nativeIds: fixture.nativeIds,
          position: document.querySelector('video').currentTime,
          paused: document.querySelector('video').paused,
          companion: window.__tcRadioSession.inspect()
        })''')
        assert evidence['selected_saved_videos'][:3] == ['switch0000', 'switch0003', 'switch0004']
        assert evidence['before_end']['video'] == 'switch0000'
        assert not evidence['before_end']['paused'] and evidence['before_end']['position'] >= 10
        page.screenshot(path=artifacts / 'selected-before-media-end.png', full_page=True)
        music.evaluate('''() => {
          const video = document.querySelector('video');
          video.loop = false; video.currentTime = video.duration - .15;
        }''')
        music.wait_for_function('fixture.boundaryReached', timeout=15000)
        evidence['at_media_end_before_provider_release'] = music.evaluate('''() => ({
          video: fixture.videoId, playingIds: fixture.playingIds,
          position: document.querySelector('video').currentTime,
          paused: document.querySelector('video').paused
        })''')
        remote.release.set()
        music.wait_for_function("fixture.playingIds.some(id => id !== 'switch0000')", timeout=15000)
        _sample(h, music)
        page.wait_for_timeout(500)
        evidence['after_end'] = music.evaluate('''() => ({
          video: fixture.videoId, playingIds: fixture.playingIds,
          nativeIds: fixture.nativeIds, watchCommands: fixture.watchCommands,
          position: document.querySelector('video').currentTime,
          paused: document.querySelector('video').paused,
          companion: window.__tcRadioSession.inspect()
        })''')
        evidence['rendered'] = page.evaluate('''() => ({
          nowPlaying: document.querySelector('.hs-now-title')?.textContent,
          highlighted: document.querySelector('tr.radio-playing')?.textContent,
          controller: window.playbackController.state()
        })''')
        evidence['heard_videos'] = [track['video_id'] for track in radio.session.heard]
        evidence['provider_videos'] = [item['videoId']
            for item in remote.playlists['PL_MIRROR_1']['tracks']]
        page.screenshot(path=artifacts / 'after-media-end.png', full_page=True)
        actual = next(video for video in evidence['after_end']['playingIds'] if video != 'switch0000')
        evidence['observed_first_successor'] = actual
        assert actual == 'switch0003', evidence
    finally:
        remote.release.set()
        (artifacts / 'pending-mirror-boundary.json').write_text(json.dumps(evidence, indent=2, default=str))
        if music is not None:
            music.close()
        if page is not None:
            page.close()
