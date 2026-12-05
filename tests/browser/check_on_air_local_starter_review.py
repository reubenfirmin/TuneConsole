"""Use the visible local-only On Air starter across the native-audio boundary."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample
from tests.browser.test_mixed_playback_browser import audio_fixture
from tests.browser.test_radio_stream_queue_sync_browser import NATIVE_QUEUE
from tests.home_fixture_support import returning_listener
from tests.test_local_source_storage import snapshot
from tests.test_playlist_mirroring import MirrorClient
from yt_playlist.library.local_audio_files import file_revision


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_visible_local_starter_prepares_and_enters_its_native_queue(
        installed_bridge, tmp_path, monkeypatch, pytestconfig):
    h = installed_bridge
    ctx = h.app.state.ctx
    returning_listener(h.store, 'radio')
    local = snapshot(tmp_path)
    del local['files']['local-file-1']
    audio_path = tmp_path / '0.wav'
    audio_path.write_bytes(audio_fixture(60, silent=True))
    local['files']['local-file-0'].update(
        revision=file_revision(audio_path.stat()), duration=60,
        title='Homeward', artist='Quiet Artist')
    ctx.local_music._publish(local)
    local_recording = h.store.conn.execute(
        "SELECT recording_id FROM track_sources WHERE local_id='local-file-0'").fetchone()[0]
    assert [row[0] for row in h.store.conn.execute(
        'SELECT source_type FROM track_sources WHERE recording_id=?', (local_recording,))] == ['local']
    titles = {f'localtail{index:04d}': f'Later song {index}' for index in range(7)}
    for index, (video, title) in enumerate(titles.items()):
        h.store.tracks.upsert_track(video, title, f'Later artist {index}', duration_s=180, available=True)
    provider = MirrorClient()
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: provider})
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")

    def native_page():
        if not provider.playlists:
            return primary
        remote = next(iter(provider.playlists.values()))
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
    music.route('https://music.youtube.com/fixture-playlist', lambda route: route.fulfill(json=[
        row['videoId'] for remote in provider.playlists.values() for row in remote['tracks']]))
    _sample(h, music)
    dispatches, navigations, document_navigations = [], [], []
    page.on('request', lambda request: dispatches.append(request.post_data_json)
            if urlsplit(request.url).path == '/play' else None)
    music.on('framenavigated', lambda frame: navigations.append(frame.url) if frame == music.main_frame else None)
    music.on('request', lambda request: document_navigations.append(request.url)
             if request.is_navigation_request() and request.frame == music.main_frame else None)
    starter = page.locator(f'.radio-seed[data-discovery-recording-id="{local_recording}"]')

    def capture(name, started):
        value = {
            'start_response': started, 'radio': ctx.radio.status(),
            'player': page.evaluate('window.playbackController.state()'),
            'bridge': h.bridge.now_playing,
            'saved': h.store.playlists.device_playlist(started['local_id']),
            'mirror': h.store.playlists.mirror_state(started['local_id']),
            'provider': provider.playlists, 'writes': provider.writes, 'creations': provider.creations,
            'audio': page.locator('audio').evaluate_all('nodes => nodes.map(audio => ({'
                'paused:audio.paused, time:audio.currentTime, duration:audio.duration, src:audio.currentSrc}))'),
            'music': music.evaluate('''() => ({native_order: fixture.nativeIds,
                video_id:fixture.videoId, paused:document.querySelector('video').paused,
                time:document.querySelector('video').currentTime,
                duration:document.querySelector('video').duration,
                loop:document.querySelector('video').loop})'''),
            'dispatches': list(dispatches), 'url_changes': list(navigations),
            'document_navigations': list(document_navigations),
            'events': h.store.history.play_events_since(0),
            'scripts': page.locator('script[src]').evaluate_all('nodes => nodes.map(node => node.src)'),
        }
        (artifacts / f'{name}.json').write_text(json.dumps(value, indent=2))
        page.screenshot(path=artifacts / f'{name}.png', full_page=True)
        return value

    try:
        expect(starter).to_be_visible(timeout=20000)
        starter.hover()
        page.screenshot(path=artifacts / 'local-starter-ready.png', full_page=True)
        with page.expect_response(lambda response: urlsplit(response.url).path == '/radio/start') as launch:
            starter.locator('.radio-seed-play').click()
        assert launch.value.status == 200
        started = launch.value.json()
        assert started['ok'], started
        first, = started['entries']
        assert (first['source'], first['recordingId']) == ('local', local_recording)
        page.wait_for_function('''() => {
          const state = window.playbackController.state();
          return state?.entry.source === 'local' && !state.starting && !state.paused &&
            [...document.querySelectorAll('audio')].some(audio => !audio.paused && audio.currentTime > .1);
        }''')
        h.eventually(lambda: ctx.radio.status()['position'] == 0)
        h.eventually(lambda: bool(provider.playlists) and
                     h.store.playlists.mirror_state(started['local_id'])['mirror_attempt'] is None)
        before = capture('local-starter-playing', started)
        saved = before['saved']['entries']
        projection, _ = h.store.playlists.transfer_projection(started['local_id'])
        expected = [row['video_id'] for row in projection]
        remote = next(iter(provider.playlists))
        assert len(expected) >= 2
        assert expected == [row['videoId'] for row in provider.playlists[remote]['tracks']]
        assert saved[0]['recording_id'] == local_recording
        assert not dispatches and not navigations
        assert music.evaluate('document.querySelector("video").paused')
        expect(page.locator('.hs-now-title')).to_have_text('Homeward')
        expect(page.locator('[role="alert"]:visible')).to_have_count(0)

        # Seeking is not listening. Let the actual local clock/range reach the
        # existing min(30 seconds, half duration) attribution threshold first.
        h.eventually(lambda: any(row['identity_key'] == first['recordingKey']
                                 for row in h.store.history.play_events_since(0)), timeout=40)
        capture('local-starter-qualified-listen', started)
        page.locator('audio').evaluate('audio => { audio.currentTime = audio.duration - .15; }')
        music.wait_for_url('**/watch?*', timeout=20000)
        music.wait_for_function('window.fixture && window.__tcNowPoller')
        music.wait_for_function('!document.querySelector("video").paused', timeout=20000)
        _sample(h, music)
        h.eventually(lambda: ctx.radio.status()['position'] == 1)
        page.wait_for_function('''() => {
          const state = window.playbackController.state();
          return state?.entry.source === 'youtube' && !state.starting && !state.paused;
        }''')
        after = capture('local-starter-native-handoff', started)
        assert after['player']['entry']['videoId'] == expected[0]
        assert after['player']['entry']['occurrenceId'] == saved[1]['id']
        assert after['saved']['entries'][:len(saved)] == saved
        assert all(audio['paused'] for audio in after['audio'])
        assert after['bridge']['video_id'] == expected[0] and after['bridge']['output_ready']
        assert parse_qs(urlsplit(music.url).query)['list'] == [remote]
        assert parse_qs(urlsplit(music.url).query)['index'] == ['0']
        assert music.evaluate('fixture.nativeIds')[:2] == expected[:2]
        expect(page.locator('.hs-now-title')).to_have_text(titles[expected[0]])
        playback_id = after['bridge']['playback_id']
        music.evaluate('window.__reviewRetainedMusic = fixture')

        music.evaluate('''async () => {
          const video = document.querySelector('video');
          video.src = URL.createObjectURL(await (await fetch(video.currentSrc)).blob());
          await video.play(); video.loop = false;
          video.currentTime = video.duration - .15;
        }''')
        try:
            h.eventually(lambda: (h.bridge.now_playing or {}).get('video_id') == expected[1] and
                         (h.bridge.now_playing or {}).get('paused') is False, timeout=15)
            h.eventually(lambda: ctx.radio.status()['position'] == 2, timeout=15)
        finally:
            capture('local-starter-after-media-end', started)
        page.wait_for_function('''video => {
          const state = window.playbackController.state();
          return state?.entry.videoId === video && !state.starting && !state.paused;
        }''', arg=expected[1])
        final = capture('local-starter-native-continuation', started)
        assert final['player']['entry']['occurrenceId'] == saved[2]['id']
        assert final['saved']['entries'][:len(saved)] == saved
        assert all(audio['paused'] for audio in final['audio'])
        assert len(dispatches) == len(document_navigations) == provider.creations == 1
        assert music.evaluate('window.__reviewRetainedMusic === fixture')
        assert final['bridge']['playback_id'] == playback_id
        assert len(ctx.radio.session.heard) == 3
        heard_keys = [row['key'] for row in ctx.radio.session.heard]
        h.eventually(lambda: [row['identity_key'] for row in h.store.history.play_events_since(0)] == heard_keys)
        expect(page.locator('.hs-now-title')).to_have_text(titles[expected[1]])
        expect(page.locator('[role="alert"]:visible')).to_have_count(0)
    finally:
        music.close()
        page.close()
