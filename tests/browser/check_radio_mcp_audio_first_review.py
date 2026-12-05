"""Independent stdio entry-point observation of audio before On Air preparation."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from threading import Event
import time

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music
from tests.browser.test_radio_stream_queue_sync_browser import NATIVE_QUEUE
from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('selection', ['track', 'automatic'])
def test_stdio_seed_output_precedes_saved_session_and_successor_planning(
        installed_bridge, selection, monkeypatch, pytestconfig):
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters
    from yt_playlist.web import radio_recording_playback

    h = installed_bridge
    ctx, provider = h.app.state.ctx, MirrorClient()
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: provider})
    returning_listener(h.store, 'radio')
    tracks = []
    for index in range(8):
        video = f'mcpaudio{index:04d}'
        h.store.tracks.upsert_track(video, f'MCP seed song {index}', f'Artist {index}',
                                   duration_s=180, available=True)
        tracks.append(h.store.tracks.track_detail(video))
    release_save, save_entered, release_plan, plan_entered = (Event() for _ in range(4))
    save = radio_recording_playback.save_generated
    factory = radio_recording_playback.RadioCandidates

    def held_save(*args, **kwargs):
        save_entered.set()
        if not release_save.wait(30):
            raise TimeoutError('Review did not release session saving')
        return save(*args, **kwargs)

    def held_plan(*args, **kwargs):
        plan_entered.set()
        if not release_plan.wait(30):
            raise TimeoutError('Review did not release successor planning')
        return factory(*args, **kwargs)

    monkeypatch.setattr(radio_recording_playback, 'save_generated', held_save)
    monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', held_plan)
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")

    def native_page():
        names = {row['video_id']: row['title'] for row in tracks}
        queue = next(iter(provider.playlists.values()), {'tracks': []})['tracks']
        return primary + '<script>const names = ' + json.dumps(names) + ''';
          fixture.title = names[fixture.videoId] || fixture.title;
          fixture.setBar(); fixture.setMedia();
          document.querySelector('video').addEventListener('playing', () => {
            fixture.audioAt ??= Date.now();
          });
        </script>''' + NATIVE_QUEUE.replace('__INITIAL_QUEUE__', json.dumps([
            row['videoId'] for row in queue])).replace('__HOLD_REFRESH__', 'false')

    h.music_content['render'] = native_page
    remote = _music(h, '?v=prior')
    remote.route('**/fixture-playlist', lambda route: route.fulfill(json=[
        row['videoId'] for queue in provider.playlists.values() for row in queue['tracks']]))
    page = h.context.new_page()
    page.set_viewport_size({'width': 1440, 'height': 1000})
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page.goto(base + '/mcp')
    page.wait_for_function('window.playbackController !== undefined')
    started_at = time.time() * 1000

    async def start():
        parameters = StdioServerParameters(command=sys.executable,
            args=['-m', 'yt_playlist.mcp_server', '--url', base])
        async with Client(parameters, raise_exceptions=True) as client:
            chosen = {'track_id': tracks[0]['recording_id']} if selection == 'track' else {}
            return (await client.call_tool('start_radio', {'selection': chosen})).structured_content

    destination = Path(pytestconfig.getoption('--output'))
    destination.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=1) as executor:
        task = executor.submit(lambda: asyncio.run(start()))
        try:
            remote.wait_for_url('**/watch?*', timeout=15000)
            remote.wait_for_function('fixture.audioAt && !document.querySelector("video").paused',
                                     timeout=15000)
            audio_at = remote.evaluate('fixture.audioAt')
            token = remote.evaluate("new URL(location.href).searchParams.get('tcPlayback')")
            assert save_entered.wait(5)
            assert ctx.radio.session is None and not task.done()
            assert not release_save.is_set() and not plan_entered.is_set()
            assert provider.creations == provider.writes == 0
            assert 'list=' not in remote.url
            release_save.set()
            h.eventually(lambda: ctx.radio.session is not None and ctx.radio.session.position == 0,
                         timeout=15)
            assert plan_entered.wait(5) and not release_plan.is_set()
            h.eventually(task.done, timeout=15)
            result = task.result()
            assert result['status'] == 'playing', result
            state = page.evaluate('window.playbackController.state()')
            assert state['entry']['radio']['episode_id'] == result['episode_id']
            assert state['entry']['playlistId'] == result['playlist_id']
            assert not state['paused'] and not state['starting'] and not state['failed']
            assert provider.creations == provider.writes == 0
            assert len(h.store.playlists.device_playlist(result['playlist_id'])['entries']) == 1
            expect(page.locator('[role="alert"]:visible')).to_have_count(0)
            page.screenshot(path=destination / f'mcp-{selection}-before-planning.png', full_page=True)
            release_plan.set()
            h.eventually(lambda: len(h.store.playlists.device_playlist(result['playlist_id'])['entries']) == 3,
                         timeout=30)
            h.eventually(lambda: remote.evaluate("fixture.playlist === 'PL_MIRROR_1'"), timeout=20)
            assert remote.evaluate("new URL(location.href).searchParams.get('tcPlayback')") == token
            assert remote.evaluate('fixture.audioAt') == audio_at
            assert remote.evaluate('fixture.watchCommands.length') == 0
            (destination / f'mcp-{selection}-audio-first.json').write_text(json.dumps({
                'entry': 'stdio MCP start_radio through normal /mcp browser relay',
                'selection': selection, 'result': result, 'state_while_planning_blocked': state,
                'call_to_fixture_playing_ms': audio_at - started_at,
                'output_before_session_save': True, 'return_before_successor_planning': True,
                'queue_attached_without_replay': True, 'provider_creations': provider.creations,
                'browser': h.context.browser.version if h.context.browser else 'persistent Chromium',
                'scripts': page.locator('script[src]').evaluate_all('(nodes) => nodes.map(n => n.src)'),
                'scope': 'Private fixture catalog, controlled Music/provider; real stdio, extension and media',
            }, indent=2) + '\n')
        finally:
            release_save.set()
            release_plan.set()
            remote.close()
            page.close()
