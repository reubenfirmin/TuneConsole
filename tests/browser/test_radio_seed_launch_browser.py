"""Time the visible seed click through real browser output before planning."""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
from threading import Event
import time
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music
from tests.browser.test_radio_stream_queue_sync_browser import NATIVE_QUEUE
from tests.home_fixture_support import returning_listener
from tests.library_image.fixtures import managed_database, report_file
from tests.test_playlist_mirroring import MirrorClient
from yt_playlist.composition.store import Store
from yt_playlist.repos.music_api import MusicAPIRepo


pytestmark = pytest.mark.browser


@pytest.fixture
def store(tmp_path, monkeypatch):
    # The same visible workflow can run on the managed actual-library snapshot.
    database = managed_database() or tmp_path / 'library.db'
    monkeypatch.setattr('yt_playlist.composition.updatecheck._raw_version', lambda: '0.0.0.dev0')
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
    prior_plays = Counter(row['video_id'] for row in h.store.history.play_events_since(0))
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
        # The seed's one-song playlist is saved before the first navigation;
        # only recommendation inputs stay blocked below.
        save_entered.set()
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
          fixture.naturalEnds = [];
          window.addEventListener('ended', event => {
            if (event.isTrusted) {
              fixture.naturalEnds.push(fixture.videoId);
              // Each next song starts at the ordinary rate while assertions
              // inspect the newly replenished queue and persisted history.
              event.target.playbackRate = 1;
            }
          }, true);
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
    responses, dispatches, launch_requests = [], [], []
    page.on('request', lambda request: launch_requests.append({
        'path': urlsplit(request.url).path, 'at': time.time() * 1000,
    }) if urlsplit(request.url).path in ('/radio/start', '/radio/seed') else None)
    page.on('request', lambda request: dispatches.append(request.post_data_json)
            if urlsplit(request.url).path == '/play' else None)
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
        save_seen = save_entered.wait(5)
        if not save_seen:
            diagnostic = Path(pytestconfig.getoption('--output'))
            diagnostic.mkdir(parents=True, exist_ok=True)
            snapshot = page.evaluate('''() => ({
                controller: window.playbackController.state(),
                status: window.playbackStatus?.snapshot,
                radioText: document.querySelector('#radio-section')?.innerText,
            })''')
            (diagnostic / 'seed-before-session-failure.json').write_text(json.dumps({
                'save_seen_before_capture': save_seen,
                'save_seen_after_browser_pump': save_entered.is_set(),
                'session_exists': ctx.radio.session is not None,
                'click_to_media_playing_ms': audio_at - clicked_at,
                'launch_requests': launch_requests, 'responses': responses,
                'snapshot': snapshot,
            }, indent=2, default=str))
            page.screenshot(path=diagnostic / 'seed-before-session-failure.png', full_page=True)
        assert save_seen
        # One create holding only the seed, with no readback or append, ran
        # before the first navigation, which opens that playlist.
        assert provider.creations == 1 and provider.writes == 0
        assert 'list=' in music.url and 'index=0' in music.url, 'the seed must open its own playlist'
        seed_token = music.evaluate("new URL(location.href).searchParams.get('tcPlayback')")
        assert seed_token
        navigation_url = music.evaluate("performance.getEntriesByType('navigation')[0].name")
        # Music's ordinary SPA cleanup may remove the launch token before the
        # saved playlist exists. Only the immutable navigation entry may prove
        # this is the document that started the seed; no queue worker is kicked
        # from the test after releasing preparation.
        music.evaluate('''() => {
          window.__seedDocument = fixture;
          window.__seedMedia = document.querySelector('video');
          const url = new URL(location.href);
          url.searchParams.delete('tcPlayback');
          history.replaceState({}, '', url);
          fixture.sample();
        }''')
        assert music.evaluate("new URL(location.href).searchParams.get('tcPlayback')") is None
        assert music.evaluate("new URL(performance.getEntriesByType('navigation')[0].name).searchParams.get('tcPlayback')") == seed_token
        release_save.set()
        h.eventually(lambda: ctx.radio.session is not None, timeout=15)
        # Preparation starts from the launch itself, before any slot rotation.
        assert entered.wait(5) and planning_positions == [-1]
        assert len(h.store.playlists.device_playlist(ctx.radio.session.local_id)['entries']) == 1
        assert provider.creations == 1 and provider.writes == 0, 'launch created a second playlist'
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
            'navigation_url': navigation_url, 'seed_token': seed_token,
            'radio_position': ctx.radio.session.position,
        }
        artifacts = (report_file('seed-click-to-playback.json').parent if actual
                     else Path(pytestconfig.getoption('--output')))
        artifacts.mkdir(parents=True, exist_ok=True)
        (artifacts / 'seed-click-to-playback.json').write_text(json.dumps(report, indent=2) + '\n')
        page.screenshot(path=artifacts / 'seed-playing-before-planning.png', full_page=True)
        release.set()
        snapshots = []

        def queue_evidence():
            session = ctx.radio.session
            saved = h.store.playlists.device_playlist(session.local_id)
            return {
                'position': session.position,
                'saved': [{'id': row['id'], 'key': row['identity_key'],
                           'video_id': row['primary_video_id']} for row in saved['entries']],
                'provider': {identity: [row['videoId'] for row in remote['tracks']]
                             for identity, remote in provider.playlists.items()},
                'heard': [row['key'] for row in session.heard],
                'bridge': h.bridge.now_playing,
                'controller': page.evaluate('window.playbackController.state()'),
                'companion': music.evaluate('window.__tcRadioSession.inspect()'),
                'music': music.evaluate('''() => ({url: location.href,
                  navigation: performance.getEntriesByType('navigation')[0].name,
                  video: fixture.videoId, nativeIds: fixture.nativeIds,
                  naturalEnds: fixture.naturalEnds, watchCommands: fixture.watchCommands,
                  refreshCommands: fixture.refreshCommands,
                  sameDocument: window.__seedDocument === fixture,
                  sameMedia: window.__seedMedia === document.querySelector('video'),
                  paused: document.querySelector('video').paused,
                  ended: document.querySelector('video').ended})'''),
                'play_requests': list(dispatches),
            }

        try:
            h.eventually(lambda: len(h.store.playlists.device_playlist(ctx.radio.session.local_id)['entries']) == 3,
                         timeout=30)
            h.eventually(lambda: all(branch['tracks'] for branch in ctx.radio.status()['directions']),
                         timeout=30)
            h.eventually(lambda: provider.creations == 1, timeout=15)
            h.eventually(lambda: music.evaluate("fixture.playlist === 'PL_MIRROR_1'"), timeout=15)
            assert music.evaluate("new URL(location.href).searchParams.get('tcPlayback')") is None
            assert music.evaluate('fixture.audioAt') == audio_at, 'queue attachment restarted seed media'
            assert music.evaluate('fixture.watchCommands.length') == 0, 'attaching Up Next must not Play again'
            assert len(dispatches) == 1, 'the seed starts through one ordinary Play request'
            for position in range(3):
                h.eventually(lambda: ctx.radio.session.position == position and
                    len(h.store.playlists.device_playlist(ctx.radio.session.local_id)['entries']) == position + 3
                    and len(provider.playlists['PL_MIRROR_1']['tracks']) == position + 3,
                    timeout=30, message=lambda: json.dumps(queue_evidence(), indent=2))
                saved = h.store.playlists.device_playlist(ctx.radio.session.local_id)['entries']
                videos = [row['primary_video_id'] for row in saved]
                keys = [row['identity_key'] for row in saved]
                assert len({row['id'] for row in saved}) == len(saved)
                assert [track['key'] for track in ctx.radio.session.tracks] == keys
                assert [row['videoId'] for row in provider.playlists['PL_MIRROR_1']['tracks']] == videos
                music.wait_for_function('''ids => {
                  const state = document.querySelector('ytmusic-player-queue').queue.store.store.getState().queue;
                  return JSON.stringify(state.items.map(item => item.playlistPanelVideoRenderer.videoId)) === JSON.stringify(ids)
                    && state.selectedItemIndex === ids.indexOf(fixture.videoId)
                    && !document.querySelector('video').paused && !document.querySelector('video').ended;
                }''', arg=videos, timeout=15000)
                page.wait_for_function('''video => {
                  const state = window.playbackController.state();
                  return state?.entry.videoId === video && !state.starting && !state.paused;
                }''', arg=videos[position], timeout=15000)
                expect(page.locator('.radio-history tr[data-recording-key]')).to_have_count(position + 1)
                expect(page.locator('tr.radio-playing')).to_have_attribute('data-recording-key', keys[position])
                h.eventually(lambda: [row['key'] for row in ctx.radio.session.heard] == keys[:position + 1])

                def recorded_once():
                    counts = Counter(row['video_id'] for row in h.store.history.play_events_since(0))
                    return all(counts[video] == prior_plays[video] + int(index <= position)
                               for index, video in enumerate(videos))

                h.eventually(recorded_once)
                assert ctx.radio.session.transition == position
                assert provider.creations == 1 and len(provider.playlists) == 1
                assert h.bridge.now_playing['playback_id'] == seed_token
                assert music.evaluate('window.__seedDocument === fixture && window.__seedMedia === document.querySelector("video")')
                assert music.evaluate('fixture.watchCommands') == []
                assert music.evaluate("performance.getEntriesByType('navigation')[0].name") == navigation_url
                assert music.evaluate("new URL(location.href).searchParams.get('tcPlayback')") is None
                assert len(dispatches) == 1, 'native endings must not dispatch another Play'
                snapshots.append(queue_evidence())
                (artifacts / 'seed-native-continuation.json').write_text(json.dumps({
                    'startup': report, 'snapshots': snapshots,
                }, indent=2) + '\n')
                page.screenshot(path=artifacts / f'seed-native-current-plus-two-{position}.png', full_page=True)
                if position < 2:
                    # Let the real media produce its trusted ended event. The
                    # fixture's native target listener chooses the loaded next
                    # item; neither the test nor companion sends a watch command.
                    music.evaluate('''() => {
                      const media = document.querySelector('video');
                      media.loop = false;
                      // Run the original clip to completion. The TLS WAV
                      // fixture does not support range seeking; speeding its
                      // real output preserves this source and media element.
                      media.playbackRate = 16;
                    }''')
                    music.wait_for_function('video => fixture.videoId === video && !document.querySelector("video").paused',
                                            arg=videos[position + 1], timeout=15000)
            assert music.evaluate('fixture.naturalEnds') == [row['music']['video'] for row in snapshots[:2]]
        except Exception:
            (artifacts / 'seed-native-continuation-failure.json').write_text(json.dumps(
                queue_evidence(), indent=2) + '\n')
            page.screenshot(path=artifacts / 'seed-native-continuation-failure.png', full_page=True)
            raise
    finally:
        release_save.set()
        release.set()
        music.close()
        page.close()
