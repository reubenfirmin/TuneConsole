"""Opt-in #1975 analysis: native queue absence with no cleanup worker."""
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


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_empty_native_queue_is_not_detected_by_home_or_header(
        installed_bridge, monkeypatch, pytestconfig):
    from tests.test_home_other_genres import seed_genres
    from tests.test_mode_cards_route import prepare_home

    h = installed_bridge
    provider = _generation_provider()
    monkeypatch.setattr(h.app.state.ctx, 'client_provider', lambda: {h.main: provider})
    bundles = seed_genres(h.store, tracks_per_lane=4)
    for tracks in bundles['all'].values():
        for track in tracks:
            provider._catalog[track['video_id']] = _track(
                track['video_id'], track['title'], track['artist'],
                set_video_id='set-' + track['video_id'])
    returning_listener(h.store, 'mixes')
    prepare_home(h.store, 1)
    primary = Path('tests/browser/fixtures/music_player.html').read_text().replace(
        "params.get('brand') || 'brand-A'", "params.get('brand') || ''")
    # Model the reported provider/player disagreement: the provider contains
    # every chosen song, but Music's actual queue store is empty. Keep real
    # media, MV3 transport, app entry points and native identity reporting.
    empty_queue = NATIVE_QUEUE.replace('__INITIAL_QUEUE__', '[]').replace(
        '__HOLD_REFRESH__', 'true').replace(
            "    fixture.advanceNative();", "    if (fixture.nativeIds.length) fixture.advanceNative();").replace(
                "    void document.querySelector('video').play();", "    if (fixture.nativeIds.length) void document.querySelector('video').play();")
    h.music_content['render'] = lambda: primary + empty_queue
    artifacts = Path(pytestconfig.getoption('--output'))
    artifacts.mkdir(parents=True, exist_ok=True)
    base = h.worker.evaluate('TC_CONFIG.appOrigin')
    page = h.context.new_page()
    page.set_viewport_size({'width': 1600, 'height': 1100})
    page.goto(base + '/')
    prior = _music(h, '?playing=true&v=prior&list=PL_prior')
    _sample(h, prior)
    plays = []
    page.on('response', lambda response: plays.append(response)
            if urlsplit(response.url).path == '/play' else None)
    card = page.locator('#gen-wheelhouse')
    expect(card.locator('.gen-poster')).to_be_visible(timeout=20000)
    chosen = json.loads(card.locator('[data-tracks]').get_attribute('data-tracks'))
    expected = [row['video_id'] for row in chosen]
    card.locator('.gen-theme').click()
    expect(card.locator('.gen-focus')).to_be_visible()
    with page.expect_response(lambda response: response.url.endswith('/home/generate')) as saved:
        card.get_by_role('button', name='Save and play this mix', exact=True).click()
    result = saved.value.json()
    page.wait_for_url('**' + result['playlist_url'])
    music = prior
    music.wait_for_url(lambda url: parse_qs(urlsplit(url).query).get('v') == [expected[0]]
                       and bool(parse_qs(urlsplit(url).query).get('list')), timeout=20000)
    music.wait_for_function('window.fixture && window.fixture.nativeIds && window.__tcNowPoller')
    music.wait_for_function('!document.querySelector("video").paused', timeout=20000)
    _sample(h, music)
    expect(page.locator('.pl-actions > .playlist-play')).to_have_attribute('aria-label', 'Pause')
    remote = provider.created[0][0]
    assert [row['videoId'] for row in provider._tracks[remote]] == expected
    assert music.evaluate('fixture.nativeIds') == []
    assert plays and plays[-1].json()['ok'] is True
    assert not [action for action in h.store.actions.get_actions() if action.kind == 'gc_generated']
    observations = [{'entry': 'Home card', 'reply': plays[-1].json(),
                     'native_ids': music.evaluate('fixture.nativeIds'), 'url': music.url}]
    page.screenshot(path=artifacts / 'empty-native-queue-home.png', full_page=True)

    # Leave the failed launch and use the ordinary saved-header Play anew.
    music.goto('https://music.youtube.com/watch?v=prior&list=PL_prior&playing=true')
    _sample(h, music)
    expect(page.locator('.pl-actions > .playlist-play')).to_have_attribute('aria-label', 'Play')
    with page.expect_response(lambda response: urlsplit(response.url).path == '/play') as header:
        page.locator('.pl-actions > .playlist-play').click()
    assert header.value.json()['ok'] is True
    music.wait_for_url(lambda url: parse_qs(urlsplit(url).query).get('v') == [expected[0]]
                       and bool(parse_qs(urlsplit(url).query).get('list')), timeout=20000)
    music.wait_for_function('window.fixture && window.fixture.nativeIds && window.__tcNowPoller')
    music.wait_for_function('!document.querySelector("video").paused', timeout=20000)
    _sample(h, music)
    expect(page.locator('.pl-actions > .playlist-play')).to_have_attribute('aria-label', 'Pause')
    assert music.evaluate('fixture.nativeIds') == []
    observations.append({'entry': 'Saved header', 'reply': header.value.json(),
                         'native_ids': music.evaluate('fixture.nativeIds'), 'url': music.url})
    page.screenshot(path=artifacts / 'empty-native-queue-header.png', full_page=True)
    assert len(plays) == 2, 'Both entry points dispatched one playback request'
    (artifacts / 'empty-native-queue.json').write_text(json.dumps({
        'provider_order': expected, 'observations': observations,
        'play_dispatches': len(plays), 'cleanup_actions': 0,
        'transport': 'real MV3 / app; controlled provider and empty Music queue; fake audio output',
        'limits': 'Queue absence was injected. Its cause and end-of-song behavior were not reproduced.',
    }, indent=2))
