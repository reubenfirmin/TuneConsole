"""Independent Mix-card launch after the Music tab closes, with native queue growth."""

from collections import Counter
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample  # noqa: F401
from tests.browser.test_generated_launch_browser import _generation_provider
from tests.browser.test_radio_stream_queue_sync_browser import NATIVE_QUEUE
from tests.conftest import _track
from tests.home_fixture_support import returning_listener


@pytest.mark.browser
@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_mix_card_delivers_full_native_queue_after_seed_first_play(
        installed_bridge, monkeypatch, output_path):
    from tests.test_home_other_genres import seed_genres
    from tests.test_mode_cards_route import prepare_home

    h = installed_bridge
    provider = _generation_provider()
    monkeypatch.setattr(h.app.state.ctx, 'client_provider', lambda: {h.main: provider})
    bundles = seed_genres(h.store, tracks_per_lane=4)
    names = {'prior': 'Prior song'}
    for tracks in bundles['all'].values():
        for track in tracks:
            names[track['video_id']] = track['title']
            provider._catalog[track['video_id']] = _track(track['video_id'], track['title'],
                track['artist'], set_video_id='set-' + track['video_id'])
    returning_listener(h.store, 'mixes')
    prepare_home(h.store, 1)
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")

    def native_document():
        script = NATIVE_QUEUE.replace('__INITIAL_QUEUE__', '[]').replace(
            '__HOLD_REFRESH__', 'false')
        for expression in ("'Song ' + Number(next.slice(-4))",
                           "'Song ' + Number(watch.videoId.slice(-4))",
                           "'Song ' + Number(fixture.videoId.slice(-4))"):
            variable = 'next' if 'next.slice' in expression else (
                'watch.videoId' if 'watch.videoId' in expression else 'fixture.videoId')
            script = script.replace(expression, f'fixture.nativeTitles[{variable}]')
        return primary + '<script>fixture.nativeTitles = ' + json.dumps(names) + ''';
          fixture.naturalEnds = [];
          window.addEventListener('ended', event => {
            if (event.isTrusted) {
              fixture.naturalEnds.push(fixture.videoId);
              event.target.playbackRate = 1;
            }
          }, true);
        </script>''' + script

    h.music_content['render'] = native_document
    h.context.route('https://music.youtube.com/fixture-playlist', lambda route: route.fulfill(json=[
        row['videoId'] for identity, _, _ in provider.created
        for row in provider._tracks.get(identity, [])]))
    destination = Path(output_path)
    destination.mkdir(parents=True, exist_ok=True)
    page = h.context.new_page()
    page.set_viewport_size({'width': 1600, 'height': 1100})
    page.goto(h.worker.evaluate('TC_CONFIG.appOrigin') + '/')
    prior = _music(h, '?playing=true&v=prior')
    _sample(h, prior)
    prior.close()
    h.eventually(lambda: h.worker.evaluate("""async () =>
        (await chrome.tabs.query({url: 'https://music.youtube.com/*'})).length === 0"""))
    card = page.locator('#gen-wheelhouse')
    expect(card.locator('.gen-poster')).to_be_visible(timeout=20000)
    chosen = json.loads(card.locator('[data-tracks]').get_attribute('data-tracks'))
    expected = [row['video_id'] for row in chosen]
    assert len(expected) >= 3
    dispatches, stages = [], []
    page.on('request', lambda request: dispatches.append(request.post_data_json)
            if request.url.endswith('/play') else None)
    card.locator('.gen-poster').focus()
    music = None

    def observation():
        return {
            'expected': expected, 'provider_created': provider.created,
            'provider_tracks': provider._tracks, 'dispatches': dispatches,
            'controller': page.evaluate('window.playbackController.state()'),
            'music_url': music.url if music else None,
            'music': music.evaluate('''() => ({video: fixture.videoId,
                nativeIds: fixture.nativeIds, playlist: fixture.playlist,
                naturalEnds: fixture.naturalEnds, watchCommands: fixture.watchCommands,
                paused: document.querySelector('video').paused,
                sameDocument: window.__reviewDocument === fixture})''') if music else None,
            'history': dict(Counter(row['video_id'] for row in h.store.history.play_events_since(0))),
        }

    try:
        with page.expect_response(lambda response: response.url.endswith('/home/generate')) as response:
            card.locator('.gen-play').click()
        result = response.value.json()
        assert response.value.status == 200 and result['playlist_url'], result
        page.wait_for_url('**' + result['playlist_url'])
        h.eventually(lambda: any(tab.url.startswith('https://music.youtube.com/watch?')
                                for tab in h.context.pages), timeout=20)
        music = next(tab for tab in h.context.pages
                     if tab.url.startswith('https://music.youtube.com/watch?'))
        music.wait_for_function('window.fixture && window.__tcNowPoller')
        music.wait_for_function('!document.querySelector("video").paused', timeout=20000)
        music.evaluate('window.__reviewDocument = fixture')
        h.eventually(lambda: len(provider.created) == 1, timeout=20)
        identity = provider.created[0][0]
        h.eventually(lambda: [row['videoId'] for row in provider._tracks.get(identity, [])] == expected,
                     timeout=20)
        music.wait_for_function('''({identity, expected}) => fixture.playlist === identity
            && JSON.stringify(fixture.nativeIds) === JSON.stringify(expected)''',
            arg={'identity': identity, 'expected': expected}, timeout=20000)
        expect(page.locator('#playlist-track-body > tr')).to_have_count(len(expected))
        expect(page.locator('.pl-actions > .playlist-play')).to_have_attribute('aria-label', 'Pause')
        for index, video in enumerate(expected[:3]):
            music.wait_for_function('''video => fixture.videoId === video
                && !document.querySelector('video').paused''', arg=video, timeout=15000)
            expect(page.locator('#playlist-track-body > tr.now-playing')).to_have_attribute('data-vid', video)
            expect(page.locator('.hs-now-title')).to_have_text(chosen[index]['title'])
            h.eventually(lambda: Counter(row['video_id'] for row in
                h.store.history.play_events_since(0))[video] == 1)
            assert music.evaluate('window.__reviewDocument === fixture')
            assert music.evaluate('fixture.nativeIds') == expected
            assert music.evaluate('fixture.watchCommands') == []
            assert len(dispatches) == 1 and len(provider.created) == 1
            stages.append(json.loads(json.dumps(observation(), default=str)))
            (destination / 'mix-native.json').write_text(json.dumps(stages, indent=2, default=str))
            page.screenshot(path=destination / f'mix-native-slot-{index}.png', full_page=True)
            if index < 2:
                music.evaluate('''() => {
                    const media = document.querySelector('video');
                    media.loop = false; media.playbackRate = 16;
                }''')
        assert music.evaluate('fixture.naturalEnds') == expected[:2]
        assert h.worker.evaluate("""async () =>
            (await chrome.tabs.query({url: 'https://music.youtube.com/*'})).length""") == 1
        expect(page.get_by_text('Changes to this playlist also happened on YouTube', exact=True)).to_have_count(0)
    except Exception:
        (destination / 'mix-native-failure.json').write_text(json.dumps(observation(), indent=2, default=str))
        page.screenshot(path=destination / 'mix-native-failure.png', full_page=True)
        raise
    finally:
        if music:
            music.close()
        page.close()
