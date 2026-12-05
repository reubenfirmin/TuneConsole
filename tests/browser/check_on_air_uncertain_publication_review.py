"""Seed-first On Air playback survives an uncertain background publication."""

import json
from pathlib import Path
import threading
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample
from tests.browser.test_radio_stream_queue_sync_browser import NATIVE_QUEUE
from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient


pytestmark = pytest.mark.browser


class LostCreateReply(MirrorClient):
    def __init__(self):
        super().__init__()
        self.fail_after_create = True
        self.lost_reply = threading.Event()
        self.readable = False

    def create_playlist(self, title, description, *, video_ids=None):
        try:
            return super().create_playlist(title, description, video_ids=video_ids)
        except OSError:
            self.lost_reply.set()
            raise

    def get_playlist(self, identity, limit=None):
        if self.lost_reply.is_set() and not self.readable:
            raise OSError('Temporary readback failure after accepted creation')
        return super().get_playlist(identity, limit)


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('resume_after_timeout', [False, True], ids=['pending-recovery', 'after-startup-timeout'])
def test_visible_starter_recovers_the_same_seed_queue_after_a_lost_create_reply(
        installed_bridge, monkeypatch, pytestconfig, resume_after_timeout):
    h = installed_bridge
    ctx = h.app.state.ctx
    provider = LostCreateReply()
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: provider})
    returning_listener(h.store, 'radio')
    titles = {f'uncertain{index:04d}': f'Recovery song {index}' for index in range(8)}
    for index, (video, title) in enumerate(titles.items()):
        h.store.tracks.upsert_track(video, title, f'Artist {index}', duration_s=180, available=True)
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")

    def native_page():
        remote = next(iter(provider.playlists.values()), {'tracks': []})
        script = NATIVE_QUEUE.replace('__INITIAL_QUEUE__', json.dumps([
            row['videoId'] for row in remote['tracks']])).replace('__HOLD_REFRESH__', 'false')
        script = script.replace("'Song ' + Number(next.slice(-4))", 'fixture.nativeTitles[next]')
        script = script.replace("'Song ' + Number(watch.videoId.slice(-4))", 'fixture.nativeTitles[watch.videoId]')
        return primary + '<script>fixture.nativeTitles = ' + json.dumps(titles) + ''';
          fixture.title = fixture.nativeTitles[fixture.videoId];
          fixture.setBar(); fixture.setMedia();
        </script>''' + script

    h.music_content['render'] = native_page
    artifacts = Path(pytestconfig.getoption('--output'))
    artifacts.mkdir(parents=True, exist_ok=True)
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    page.set_viewport_size({'width': 1600, 'height': 1100})
    page.goto(base + '/#radio')
    music = _music(h, '?v=prior')
    music.route('**/fixture-playlist', lambda route: route.fulfill(json=[
        row['videoId'] for remote in provider.playlists.values() for row in remote['tracks']]))
    _sample(h, music)
    navigations = []
    music.on('framenavigated', lambda frame: navigations.append(frame.url) if frame == music.main_frame else None)
    responses = []

    def capture_response(response):
        if urlsplit(response.url).path in ('/radio/start', '/play'):
            responses.append({'path': urlsplit(response.url).path, 'status': response.status,
                              'body': response.json()})

    page.on('response', capture_response)
    seed = page.locator('.radio-seed').first
    expect(seed).to_be_visible(timeout=20000)
    seed.hover()
    page.screenshot(path=artifacts / 'uncertain-starter-ready.png', full_page=True)
    try:
        with page.expect_response(lambda response: urlsplit(response.url).path == '/radio/start') as launch:
            seed.locator('.radio-seed-play').click()
        assert launch.value.status == 200
        result = launch.value.json()
        assert result['ok'], result
        h.eventually(lambda: provider.lost_reply.is_set(), timeout=15)
        h.eventually(lambda: ctx.radio.status()['position'] == 0, timeout=15)
        page.wait_for_function('''() => {
          const state = window.playbackController.state();
          return state?.entry.radio && !state.starting && !state.paused;
        }''')
        # #2003 explicitly requires actual seed output before any publication.
        # A lost background create reply must preserve that sounding seed.
        music.wait_for_function('!document.querySelector("video").paused')
        h.eventually(lambda: len(h.store.playlists.device_playlist(result['local_id'])['entries']) == 3)
        before = {
            'start_response': result,
            'saved': h.store.playlists.device_playlist(result['local_id']),
            'mirror': h.store.playlists.mirror_state(result['local_id']),
            'provider': provider.playlists, 'radio': ctx.radio.status(),
            'navigations': list(navigations), 'responses': list(responses),
        }
        (artifacts / 'uncertain-starter-pending.json').write_text(json.dumps(before, indent=2))
        page.screenshot(path=artifacts / 'uncertain-starter-pending.png', full_page=True)
        assert before['radio']['position'] == 0
        assert before['mirror']['mirror_attempt'] is not None
        assert before['saved']['entries']
        assert len(navigations) == 1 and 'list=' not in navigations[0]
        seed_token = music.evaluate("new URL(location.href).searchParams.get('tcPlayback')")
        original_saved = before['saved']['entries']
        assert len(provider.playlists) == provider.creations == 1 and provider.writes == 0
        expect(page.locator('[role="alert"]:visible')).to_have_count(0)
        if resume_after_timeout:
            # Cross the previous startup deadline with publication unavailable.
            # The new seed-first contract must keep actual output usable rather
            # than entering that older mirror-dependent startup timeout.
            page.evaluate('window.reviewPublicationWaitAt = performance.now()')
            page.wait_for_function('performance.now() - window.reviewPublicationWaitAt > 31000',
                                   timeout=40000, polling=100)
            retry = {
                'radio': ctx.radio.status(),
                'player': page.evaluate('window.playbackController.state()'),
                'saved': h.store.playlists.device_playlist(result['local_id']),
                'mirror': h.store.playlists.mirror_state(result['local_id']),
                'provider': provider.playlists, 'writes': provider.writes, 'creations': provider.creations,
                'navigations': list(navigations), 'responses': list(responses),
                'events': h.store.history.play_events_since(0),
            }
            (artifacts / 'uncertain-starter-retry-ready.json').write_text(json.dumps(retry, indent=2))
            page.screenshot(path=artifacts / 'uncertain-starter-retry-ready.png', full_page=True)
            assert retry['radio']['position'] == 0
            assert retry['saved']['entries'] == original_saved
            assert retry['player']['entry']['occurrenceId'] == result['entries'][0]['occurrenceId']
            assert not retry['player']['starting'] and not retry['player']['paused']
            assert not music.evaluate('document.querySelector("video").paused')
            assert len(navigations) == 1 and provider.creations == 1 and provider.writes == 0
            expect(page.locator('.global-now-playing').get_by_role('button', name='Pause', exact=True)).to_be_enabled()
            expect(page.locator('[role="alert"]:visible')).to_have_count(0)
        provider.readable = True
        music.wait_for_url('**/watch?*', timeout=20000)
        music.wait_for_function('window.fixture && window.__tcNowPoller')
        music.wait_for_function('!document.querySelector("video").paused', timeout=20000)
        _sample(h, music)
        h.eventually(lambda: ctx.radio.status()['position'] == 0, timeout=20)
        page.wait_for_function('''() => {
          const state = window.playbackController.state();
          return state?.entry.radio && !state.starting && !state.paused;
        }''', timeout=15000)
        h.eventually(lambda: len(h.store.playlists.device_playlist(result['local_id'])['entries']) == 3,
                     timeout=20)
        h.eventually(lambda: len(music.evaluate('fixture.nativeIds')) == 3, timeout=20)
        h.eventually(lambda: music.evaluate("fixture.playlist === 'PL_MIRROR_1'"), timeout=20)
        first, = result['entries']
        saved = h.store.playlists.device_playlist(result['local_id'])
        projection, _ = h.store.playlists.transfer_projection(result['local_id'])
        expected = [row['video_id'] for row in projection]
        remote = next(iter(provider.playlists))
        after = {
            'radio': ctx.radio.status(), 'player': page.evaluate('window.playbackController.state()'),
            'bridge': h.bridge.now_playing, 'music_url': music.url,
            'saved': saved, 'mirror': h.store.playlists.mirror_state(result['local_id']),
            'provider': provider.playlists, 'writes': provider.writes, 'creations': provider.creations,
            'native_order': music.evaluate('fixture.nativeIds'),
            'navigations': navigations, 'responses': responses,
            'scripts': page.locator('script[src]').evaluate_all('nodes => nodes.map(node => node.src)'),
        }
        (artifacts / 'uncertain-starter-confirmed.json').write_text(json.dumps(after, indent=2))
        page.screenshot(path=artifacts / 'uncertain-starter-confirmed.png', full_page=True)
        assert after['bridge']['video_id'] == first['videoId']
        assert after['player']['entry']['occurrenceId'] == first['occurrenceId']
        assert len(expected) == 3
        assert after['native_order'] == expected
        assert [row['videoId'] for row in provider.playlists[remote]['tracks']] == expected
        assert saved['entries'] == before['saved']['entries']
        assert after['mirror']['mirror_attempt'] is None
        assert provider.creations == provider.writes == 1
        assert len(navigations) == 1
        assert music.evaluate("new URL(location.href).searchParams.get('tcPlayback')") == seed_token
        assert music.evaluate('fixture.videoId') == first['videoId']
        assert music.evaluate('fixture.watchCommands') == []
        expect(page.locator('.hs-now-title')).to_have_text(first['title'])
        expect(page.locator('[role="alert"]:visible')).to_have_count(0)
        expect(page.locator('.radio-start-spinner:visible')).to_have_count(0)
    finally:
        provider.readable = True
        music.close()
        page.close()
