"""Independent normal-entry recovery with the installed extension and fixture Music."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample
from tests.browser.test_generated_launch_browser import _generation_provider
from tests.browser.test_radio_stream_queue_sync_browser import NATIVE_QUEUE
from tests.conftest import _track
from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_on_air_starter_recovers_after_the_music_tab_is_closed(
        installed_bridge, monkeypatch, pytestconfig):
    h = installed_bridge
    ctx = h.app.state.ctx
    remote = MirrorClient()
    monkeypatch.setattr(ctx, 'client_provider', lambda: {h.main: remote})
    returning_listener(h.store, 'radio')
    for index in range(8):
        h.store.tracks.upsert_track(f'recover{index:04d}', f'Recovery song {index}',
                                    f'Artist {index}', duration_s=180, available=True)
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")
    # The #2003 seed-first path opens Music before its provider playlist exists.
    # Keep Music's queue API available so normal maintenance can attach it later.
    def native_page():
        rows = next(iter(remote.playlists.values()), {'tracks': []})['tracks']
        titles = {f'recover{index:04d}': f'Recovery song {index}' for index in range(8)}
        titles['prior'] = 'First song'
        script = NATIVE_QUEUE.replace('__INITIAL_QUEUE__', json.dumps([
            row['videoId'] for row in rows])).replace('__HOLD_REFRESH__', 'false')
        script = script.replace("'Song ' + Number(next.slice(-4))", 'fixture.nativeTitles[next]')
        script = script.replace("'Song ' + Number(watch.videoId.slice(-4))", 'fixture.nativeTitles[watch.videoId]')
        return primary + '<script>fixture.nativeTitles = ' + json.dumps(titles) + ''';
          fixture.title = fixture.nativeTitles[fixture.videoId] || fixture.title;
          fixture.setBar(); fixture.setMedia();
        </script>''' + script

    h.music_content['render'] = native_page
    h.context.route('https://music.youtube.com/fixture-playlist', lambda route: route.fulfill(json=[
        row['videoId'] for playlist in remote.playlists.values() for row in playlist['tracks']]))
    artifacts = Path(pytestconfig.getoption('--output'))
    artifacts.mkdir(parents=True, exist_ok=True)
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    page.set_viewport_size({'width': 1600, 'height': 1100})
    page.goto(base + '/#radio')
    prior = _music(h, '?playing=true&v=prior')
    _sample(h, prior)
    prior.close()
    h.eventually(lambda: h.worker.evaluate("""async () =>
      (await chrome.tabs.query({url: 'https://music.youtube.com/*'})).length === 0"""))
    seeds = page.locator('.radio-seed')
    expect(seeds.first).to_be_visible(timeout=20000)
    seeds.first.hover()
    expect(seeds.first.locator('.radio-seed-play')).to_be_visible()
    page.screenshot(path=artifacts / 'closed-tab-on-air-starters.png', full_page=True)
    with page.expect_response(lambda response: response.url.endswith('/radio/start')) as response:
        with h.context.expect_page() as opened:
            seeds.first.locator('.radio-seed-play').click()
    assert response.value.status == 200
    started = response.value.json()
    assert started['ok'], started
    music = opened.value
    dispatches = []
    # Subsequent native transitions must not issue another shared Play request.
    page.on('request', lambda request: dispatches.append(request.url)
            if urlsplit(request.url).path == '/play' else None)
    music.wait_for_url('**/watch?*', timeout=20000)
    music.wait_for_function('window.fixture && window.__tcNowPoller')
    music.wait_for_function('!document.querySelector("video").paused', timeout=20000)
    _sample(h, music)
    page.wait_for_function('''() => {
      const state = window.playbackController.state();
      return state?.entry.radio && !state.starting && !state.paused;
    }''', timeout=20000)
    h.eventually(lambda: ctx.radio.status()['position'] == 0)
    expect(page.locator('.radio-session')).to_be_visible()
    expect(page.locator('.radio-direction')).to_have_count(4)
    page.wait_for_function('''() => [...document.querySelectorAll('.radio-direction')]
      .every(stream => stream.querySelector('.radio-proposed-track'))''', timeout=20000)
    query = parse_qs(urlsplit(music.url).query)
    first, = started['entries']
    assert query['v'] == [first['videoId']]
    h.eventually(lambda: len(h.store.playlists.transfer_projection(started['local_id'])[0]) == 3)
    # MirrorClient updates remote state outside extension/worker/playlists.js, so
    # onReconciled does not fire; if radio-queue precedes radio-publish, the
    # extension's private retry observes its 8s non-forced cooldown (first retry ~9.5s).
    h.eventually(lambda: music.evaluate("fixture.playlist === 'PL_MIRROR_1' && fixture.nativeIds.length === 3"), timeout=15)
    projection, _ = h.store.playlists.transfer_projection(started['local_id'])
    assert len(projection) == 3
    assert music.evaluate('fixture.nativeIds') == [row['video_id'] for row in projection]
    assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']] == [
        row['video_id'] for row in projection]
    assert remote.creations == 1
    assert h.worker.evaluate("""async () =>
      (await chrome.tabs.query({url: 'https://music.youtube.com/*'})).length""") == 1
    h.eventually(lambda: len([event for event in h.store.history.play_events_since(0)
                             if event['video_id'] == first['videoId']]) == 1)
    token = h.bridge.now_playing['playback_id']
    heard = [first['videoId']]
    for position in (1, 2):
        expected = h.store.playlists.device_playlist(started['local_id'])['entries'][position]
        subject = h.store.conn.execute('''SELECT s.video_id,r.identity_key
            FROM track_sources s JOIN recordings r ON r.id=s.recording_id
            WHERE s.id=? AND r.id=?''',
            (expected['track_source_id'], expected['recording_id'])).fetchone()
        assert subject is not None
        source = subject['video_id']
        previous_listens = len([event for event in h.store.history.play_events_since(0)
                                if event['video_id'] == source])
        music.evaluate('''async () => {
          const video = document.querySelector('video');
          video.loop = false;
          video.src = URL.createObjectURL(await (await fetch(video.currentSrc)).blob());
          await video.play(); video.currentTime = video.duration - .1;
        }''')
        h.eventually(lambda: ctx.radio.status()['position'] == position)
        expect(page.locator('tr.radio-playing')).to_have_attribute(
            'data-recording-key', subject['identity_key'])
        h.eventually(lambda: len([event for event in h.store.history.play_events_since(0)
                                 if event['video_id'] == source]) == previous_listens + 1)
        assert h.bridge.now_playing['playback_id'] == token
        assert h.bridge.now_playing['video_id'] == source
        heard.append(source)
    assert not dispatches and remote.creations == 1
    h.eventually(lambda: len(remote.playlists['PL_MIRROR_1']['tracks']) == 5)
    page.screenshot(path=artifacts / 'closed-tab-on-air-confirmed.png', full_page=True)
    (artifacts / 'closed-tab-on-air.json').write_text(json.dumps({
        'starter_response': started, 'music_url': music.url,
        'player': page.evaluate('window.playbackController.state()'),
        'radio': ctx.radio.status(), 'provider': remote.playlists,
        'provider_creations': remote.creations,
        'heard': heard, 'extra_play_requests': dispatches,
        'client_scripts': page.locator('script[src]').evaluate_all(
            'scripts => scripts.map(script => script.src)'),
        'transport': 'installed MV3 extension; fixture Music APIs and audio output',
    }, indent=2))
    music.close()
    page.close()


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_mix_card_after_closed_music_tab_keeps_the_complete_native_order(
        installed_bridge, monkeypatch, pytestconfig):
    from tests.test_home_other_genres import seed_genres
    from tests.test_mode_cards_route import prepare_home

    h = installed_bridge
    provider = _generation_provider()
    monkeypatch.setattr(h.app.state.ctx, 'client_provider', lambda: {h.main: provider})
    bundles = seed_genres(h.store, tracks_per_lane=4)
    for tracks in bundles['all'].values():
        for track in tracks:
            provider._catalog[track['video_id']] = _track(track['video_id'], track['title'],
                track['artist'], set_video_id='set-' + track['video_id'])
    returning_listener(h.store, 'mixes')
    prepare_home(h.store, 1)
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")

    def native_page():
        if not provider.created:
            return primary
        identity = provider.created[-1][0]
        tracks = provider._tracks[identity]
        titles = {vid: row['title'] for vid, row in provider._catalog.items()}
        script = NATIVE_QUEUE.replace('__INITIAL_QUEUE__', json.dumps([row['videoId'] for row in tracks])).replace(
            '__HOLD_REFRESH__', 'false').replace(
                "'Song ' + Number(fixture.videoId.slice(-4))", 'fixture.nativeTitles[fixture.videoId]').replace(
                "'Song ' + Number(next.slice(-4))", 'fixture.nativeTitles[next]').replace(
                "'Song ' + Number(watch.videoId.slice(-4))", 'fixture.nativeTitles[watch.videoId]')
        return primary + '<script>fixture.nativeTitles = ' + json.dumps(titles) + ''';
          fixture.title = fixture.nativeTitles[fixture.videoId] || fixture.title;
          fixture.setBar(); fixture.setMedia();
        </script>''' + script

    # The local TLS origin serves even the first extension-created navigation,
    # before Playwright can attach interception to that new browser tab.
    h.music_content['render'] = native_page
    h.context.route('https://music.youtube.com/fixture-playlist', lambda route: route.fulfill(json=(
        [row['videoId'] for row in provider._tracks[provider.created[-1][0]]] if provider.created else [])))
    artifacts = Path(pytestconfig.getoption('--output'))
    artifacts.mkdir(parents=True, exist_ok=True)
    page = h.context.new_page()
    page.set_viewport_size({'width': 1600, 'height': 1100})
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page.goto(base + '/')
    prior = _music(h, '?playing=true&v=prior')
    _sample(h, prior)
    prior.close()
    h.eventually(lambda: h.worker.evaluate("""async () =>
      (await chrome.tabs.query({url: 'https://music.youtube.com/*'})).length === 0"""))
    card = page.locator('#gen-wheelhouse')
    expect(card.locator('.gen-poster')).to_be_visible(timeout=20000)
    chosen = json.loads(card.locator('[data-tracks]').get_attribute('data-tracks'))
    assert len(chosen) > 1
    dispatches = []
    page.on('request', lambda request: dispatches.append(request.post_data_json)
            if urlsplit(request.url).path == '/play' else None)
    card.locator('.gen-poster').focus()
    with page.expect_response(lambda response: response.url.endswith('/home/generate')) as response:
        card.locator('.gen-play').click()
    result = response.value.json()
    assert response.value.status == 200 and result['playlist_url'], result
    page.wait_for_url('**' + result['playlist_url'])
    # The card first opens a temporary preparation window and closes it after
    # handoff. Observe the extension's Music tab, rather than that first popup.
    h.eventually(lambda: any(tab.url.startswith('https://music.youtube.com/watch?')
                            for tab in h.context.pages), timeout=20)
    music = next(tab for tab in h.context.pages
                 if tab.url.startswith('https://music.youtube.com/watch?'))
    music.wait_for_url('**/watch?*', timeout=20000)
    music.wait_for_function('window.fixture && window.__tcNowPoller')
    music.wait_for_function('!document.querySelector("video").paused', timeout=20000)
    _sample(h, music)
    query = parse_qs(urlsplit(music.url).query)
    identity = query['list'][0]
    expected = [row['video_id'] for row in chosen]
    h.eventually(lambda: [row['videoId'] for row in provider._tracks[identity]] == expected, timeout=15)
    h.eventually(lambda: music.evaluate('fixture.nativeIds') == expected, timeout=15)
    assert [row['videoId'] for row in provider._tracks[identity]] == expected
    assert music.evaluate('fixture.nativeIds') == expected
    expect(page.locator('#playlist-track-body > tr')).to_have_count(len(expected))
    expect(page.locator('.pl-actions > .playlist-play')).to_have_attribute('aria-label', 'Pause')
    expect(page.locator('.hs-now-title')).to_have_text(chosen[0]['title'])
    page.screenshot(path=artifacts / 'closed-tab-mix-started.png', full_page=True)
    heard = [expected[0]]
    for video in expected[1:3]:
        music.evaluate('fixture.advanceNative()')
        _sample(h, music)
        h.eventually(lambda: h.bridge.now_playing.get('video_id') == video)
        expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute('data-vid', video)
        expect(page.locator('.hs-now-title')).to_have_text(
            next(row['title'] for row in chosen if row['video_id'] == video))
        assert parse_qs(urlsplit(music.url).query)['list'] == [identity]
        heard.append(video)
    assert len(provider.created) == 1 and len(dispatches) == 1
    assert h.worker.evaluate("""async () =>
      (await chrome.tabs.query({url: 'https://music.youtube.com/*'})).length""") == 1
    expect(page.get_by_text('Changes to this playlist also happened on YouTube', exact=True)).to_have_count(0)
    page.screenshot(path=artifacts / 'closed-tab-mix-native-successor.png', full_page=True)
    (artifacts / 'closed-tab-mix.json').write_text(json.dumps({
        'response': result, 'chosen': chosen, 'native_order': music.evaluate('fixture.nativeIds'),
        'heard': heard, 'dispatches': dispatches, 'music_url': music.url,
        'provider_created': provider.created,
        'transport': 'installed MV3 extension; fixture Music APIs and audio output',
    }, indent=2))
    music.close()
    page.close()
