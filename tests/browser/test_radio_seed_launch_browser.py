"""Time the visible seed click through real browser output before planning."""
from contextlib import closing
import json
from pathlib import Path
from threading import Event
import time

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music
from tests.browser.test_radio_stream_queue_sync_browser import NATIVE_QUEUE
from tests.home_fixture_support import returning_listener
from tests.library_image.fixtures import managed_database, report_file
from tests.test_playlist_mirroring import MirrorClient
from yt_playlist.core.store import Store
from yt_playlist.repos.music_api import MusicAPIRepo


pytestmark = pytest.mark.browser


@pytest.fixture
def store(tmp_path, monkeypatch):
    # The same visible workflow can run on the managed actual-library snapshot.
    database = managed_database() or tmp_path / 'library.db'
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    result = Store(database)
    with closing(result.conn):
        result.init_schema()
        with result.conn.atomic():
            result.conn.execute('UPDATE radio_sessions SET selected=0 WHERE selected=1')
        yield result


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_visible_seed_plays_before_recommendation_inputs_load(
        installed_bridge, monkeypatch, pytestconfig):
    from yt_playlist.web import radio_recording_playback

    h = installed_bridge
    ctx, provider = h.app.state.ctx, MirrorClient()
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: provider})
    returning_listener(h.store, 'radio')
    actual = managed_database() is not None
    if not actual:
        for index in range(8):
            h.store.tracks.upsert_track(f'quick{index:06d}', f'Song {index}', f'Artist {index}',
                                       duration_s=180, available=True)
    stages = []

    def observe(owner, method):
        original = getattr(owner, method)

        def timed(*args, **kwargs):
            started = time.time() * 1000
            try:
                return original(*args, **kwargs)
            finally:
                stages.append({'stage': method, 'at': started, 'ms': time.time() * 1000 - started})

        monkeypatch.setattr(owner, method, timed)

    for owner, method in ((MusicAPIRepo, 'member_sources'),
                          (h.store.playlists, 'occurrence_playback_context'),
                          (provider, 'create_playlist'), (provider, 'get_playlist')):
        observe(owner, method)
    release, entered = Event(), Event()
    save_entered, release_save = Event(), Event()
    save = radio_recording_playback.save_generated

    def blocked_session(*args, **kwargs):
        save_entered.set()
        if not release_save.wait(30):
            raise TimeoutError('Test did not release session creation')
        return save(*args, **kwargs)

    monkeypatch.setattr(radio_recording_playback, 'save_generated', blocked_session)
    factory = radio_recording_playback.RadioCandidates
    planning_positions = []

    def blocked_inputs(*args, **kwargs):
        planning_positions.append(ctx.radio.session.position)
        entered.set()
        if not release.wait(30):
            raise TimeoutError('Test did not release recommendation inputs')
        return factory(*args, **kwargs)

    monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', blocked_inputs)
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")

    def native_page():
        tracks = ctx.radio.session.tracks if ctx.radio.session else []
        names = {row['video_id']: row['title'] for row in tracks if row.get('video_id')}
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
    music = _music(h, '?v=prior')
    music.route('**/fixture-playlist', lambda route: route.fulfill(json=[
        row['videoId'] for remote in provider.playlists.values() for row in remote['tracks']]))
    page = h.context.new_page()
    page.set_viewport_size({'width': 1440, 'height': 900})
    page.goto(h.worker.evaluate('TC_CONFIG.appOrigin') + '/#radio')
    responses = []
    page.on('response', lambda response: responses.append({
        'path': response.url.rsplit('/', 1)[-1], 'at': time.time() * 1000,
        'body': response.json(),
    }) if response.url.rsplit('/', 1)[-1] in ('start', 'play') else None)
    page.evaluate('''document.addEventListener('click', event => {
      if (event.target.closest('.radio-seed-play')) window.seedClickAt = Date.now();
    }, true)''')
    try:
        seed = page.locator('.radio-seed').first
        expect(seed).to_be_visible(timeout=30000)
        seed.hover()
        seed.locator('.radio-seed-play').click()
        music.wait_for_url('**/watch?*', timeout=15000)
        music.wait_for_function('window.fixture?.audioAt && !document.querySelector("video").paused',
                                timeout=15000)
        audio_at = music.evaluate('fixture.audioAt')
        clicked_at = page.evaluate('seedClickAt')
        assert save_entered.wait(5)
        assert ctx.radio.session is None, 'saved session creation is still deliberately blocked'
        assert provider.creations == 0 and provider.writes == 0
        assert 'list=' not in music.url, 'a known seed must not wait for a native playlist'
        assert not release_save.is_set(), 'audio must start before any session/version/mirror work'
        seed_token = music.evaluate("new URL(location.href).searchParams.get('tcPlayback')")
        release_save.set()
        h.eventually(lambda: ctx.radio.session is not None and ctx.radio.session.position == 0, timeout=15)
        assert entered.wait(5) and planning_positions == [0]
        assert len(h.store.playlists.device_playlist(ctx.radio.session.local_id)['entries']) == 1
        assert provider.creations == 0 and provider.writes == 0
        assert not release.is_set(), 'audio must start while recommendation preparation is blocked'
        page.wait_for_function('''() => {
          const state = window.playbackController.state();
          return state?.entry.radio && !state.starting && !state.paused;
        }''', timeout=10000)
        expect(page.locator('[role="alert"]:visible')).to_have_count(0)
        report = {
            'dataset': 'managed actual library' if actual else 'eight controlled recordings',
            'browser': h.context.browser.version if h.context.browser else 'persistent Chromium',
            'provider': 'controlled Music API; real extension, DOM, media and bridge',
            'click_to_media_playing_ms': audio_at - clicked_at,
            'responses': [{**row, 'after_click_ms': row['at'] - clicked_at} for row in responses],
            'stages_before_audio': [{**row, 'after_click_ms': row['at'] - clicked_at}
                                   for row in stages if clicked_at <= row['at'] <= audio_at],
            'planning_positions': planning_positions, 'music_url': music.url,
            'radio_position': ctx.radio.session.position,
        }
        artifacts = (report_file('seed-click-to-playback.json').parent if actual
                     else Path(pytestconfig.getoption('--output')))
        artifacts.mkdir(parents=True, exist_ok=True)
        (artifacts / 'seed-click-to-playback.json').write_text(json.dumps(report, indent=2) + '\n')
        page.screenshot(path=artifacts / 'seed-playing-before-planning.png', full_page=True)
        release.set()
        h.eventually(lambda: len(h.store.playlists.device_playlist(ctx.radio.session.local_id)['entries']) == 3,
                     timeout=30)
        h.eventually(lambda: all(branch['tracks'] for branch in ctx.radio.status()['directions']),
                     timeout=30)
        h.eventually(lambda: provider.creations == 1, timeout=15)
        ctx.radio.work.start_worker(ctx.radio._sync_recording_queue, args=(ctx.radio.session,),
                                    name='test-radio-native-seed-attachment')
        h.eventually(lambda: music.evaluate("fixture.playlist === 'PL_MIRROR_1'"), timeout=15)
        assert music.evaluate("new URL(location.href).searchParams.get('tcPlayback')") == seed_token
        assert music.evaluate('fixture.audioAt') == audio_at, 'queue attachment restarted seed media'
        assert music.evaluate('fixture.watchCommands.length') == 0, 'attaching Up Next must not Play again'
    finally:
        release_save.set()
        release.set()
        music.close()
        page.close()
