"""TV ownership through the installed MV3 bridge and actual browser media.

Music's private APIs and the YouTube iframe API are controlled. Navigation,
application routes, extension worlds, WebSocket and media pause/play are real.
"""
import hashlib
from pathlib import Path
import re
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from tests.browser import test_extension_lifecycle_browser as lifecycle
from tests.browser.test_extension_lifecycle_browser import installed_bridge  # noqa: F401
from tests.browser.test_radio_queue_transitions_browser import _wait_for_song
from tests.browser.test_tv_browser import store, tv_ui  # noqa: F401
from tests.browser.test_tv_navigation_browser import start_tv
from yt_playlist.web.fao_static import STATIC_BUNDLES


@pytest.fixture
def page(installed_bridge):
    page = installed_bridge.context.new_page()
    yield page
    page.close()


@pytest.fixture
def live_app(installed_bridge):
    return installed_bridge.worker.evaluate('TC_CONFIG.appOrigin')


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
def test_native_music_play_retires_tv_and_mix_play_pauses_the_retained_iframe(
        installed_bridge, page, live_app, tv_ui, store):
    h = installed_bridge
    h.music_content['render'] = lambda: lifecycle.HTML.read_text().replace(
        "params.get('audible') === 'true'", "true")
    page.set_viewport_size({'width': 1440, 'height': 1000})
    loaded = {}
    assets = {'tv.js', 'home-shell.js'}

    def asset(response):
        name = urlsplit(response.url).path.removeprefix('/static/')
        if name in assets:
            loaded[name] = hashlib.sha256(response.body()).hexdigest()

    page.on('response', asset)
    other = lifecycle._music(h, '?playing=true&v=other-song')
    h.eventually(lambda: (h.bridge.now_playing or {}).get('video_id') == 'other-song')
    page.unroute('**/home/tv/takeover')
    start_tv(page, live_app, store)
    assert other.locator('video').evaluate('(video) => video.paused')
    # Give the controlled iframe API real media in its retained browsing context.
    page.evaluate('''async () => {
        const p = window.tvPlayer, frame = window.originalTvFrame;
        const video = frame.contentDocument.createElement('video');
        video.src = 'https://music.youtube.com/fixture.wav?audible=true'; video.loop = true;
        frame.contentDocument.body.append(video); window.embeddedMedia = video;
        const state = data => {p.state = data; p.options.events.onStateChange({data,target:p});};
        video.addEventListener('playing', () => state(1));
        video.addEventListener('pause', () => state(2));
        p.playVideo = () => {window.tvCalls.push(['play',p.id]); void video.play();};
        p.pauseVideo = () => {window.tvCalls.push(['pause',p.id]); video.pause();};
        p.getCurrentTime = () => video.currentTime;
        await video.play();
    }''')
    iid = store.accounts.get_accounts()[0].id
    pid = store.playlists.upsert_playlist(iid, 'PLMIX', 'More of what you love', 1, 'mix', 1)
    track = store.tracks.upsert_track('mix-song', 'First song', 'Recording artist', 'Album', 200, 1)
    store.playlists.set_playlist_tracks(pid, [track])
    page.evaluate('url => location.assign(url)', f'{live_app}/playlist/{pid}')
    expect(page.get_by_role('heading', name='More of what you love', exact=True)).to_be_visible()
    card = page.locator('.global-now-playing')
    expect(card.locator('.hs-now-title')).to_have_text('Video 0')
    expect(card.locator('.hs-source')).to_have_text('Back to TV')
    expect(card.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    assert page.evaluate('!window.embeddedMedia.paused')
    # A muted Music tab cannot displace the TV that is actually playing.
    other.evaluate('document.querySelector("video").muted = true')
    other.get_by_role('button', name='Play or pause', exact=True).click()
    other.wait_for_function('!document.querySelector("video").paused')
    lifecycle._sample(h, other)
    h.eventually(lambda: (h.bridge.now_playing or {}).get('muted') is True)
    page.evaluate('window.playbackStatus.refresh()')
    expect(card.locator('.hs-now-title')).to_have_text('Video 0')
    assert page.evaluate('!window.embeddedMedia.paused && window.tvPlaybackControls.active()')
    # A real unmuted Play travels through MAIN, the worker and the server.
    other.evaluate('document.querySelector("video").muted = false')
    lifecycle._sample(h, other)
    h.eventually(lambda: (h.bridge.now_playing or {}).get('muted') is False)
    h.eventually(lambda: (h.bridge.now_playing or {}).get('paused') is False)
    page.evaluate('window.playbackStatus.refresh()')
    expect(card.locator('.hs-now-title')).to_have_text('First song')
    expect(card.locator('.hs-source')).to_have_count(0)
    page.wait_for_function('window.embeddedMedia.paused && !window.tvPlaybackControls.active()')
    assert page.evaluate('window.playbackStatus.progress().videoId') == 'other-song'
    card.get_by_role('button', name='Pause', exact=True).click()
    other.wait_for_function('document.querySelector("video").paused')
    # Navigation back does not launch TV. Deliberate Play pauses Music first.
    page.evaluate('url => location.assign(url)', live_app + '/#tv')
    expect(page.locator('.tv-player iframe')).to_be_visible()
    assert page.evaluate('window.embeddedMedia.paused')
    page.get_by_role('button', name='Now playing: Video 0', exact=True).click()
    page.wait_for_function('!window.embeddedMedia.paused && window.tvPlaybackControls.active()')
    assert other.locator('video').evaluate('(video) => video.paused')
    page.evaluate('url => location.assign(url)', f'{live_app}/playlist/{pid}')
    expect(page.get_by_role('heading', name='More of what you love', exact=True)).to_be_visible()
    page.locator('.pl-actions').get_by_role('button', name='Play', exact=True).click()
    _wait_for_song(other, 'mix-song')
    other.wait_for_function("window.fixture && window.__tcNowPoller && !document.querySelector('video').paused")
    lifecycle._sample(h, other)
    # An unconfirmed mirror plays through the authoritative app queue. The
    # selected playlist stays the same even without a native list parameter.
    page.wait_for_function('''id => {
        const state = window.playbackController.state();
        return state?.entry.playlistId === id && state.entry.videoId === 'mix-song'
            && !state.starting && !state.paused;
    }''', arg=pid)
    h.eventually(lambda: (h.bridge.now_playing or {}).get('video_id') == 'mix-song')
    h.eventually(lambda: (h.bridge.now_playing or {}).get('output_ready') is True)
    page.evaluate('window.playbackStatus.refresh()')
    expect(card.locator('.hs-now-title')).to_have_text('First song')
    expect(card.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    expect(card.locator('.hs-source')).to_have_count(0)
    expect(page.locator('.playlist-play')).to_have_attribute('aria-label', 'Pause')
    assert page.evaluate('window.embeddedMedia.paused && !window.tvPlaybackControls.active()')
    assert page.evaluate('window.originalTvFrame === document.querySelector(".tv-player iframe")')
    assert page.evaluate('window.playbackStatus.progress().videoId') == 'mix-song'
    expect(page.locator('tr[data-vid="mix-song"]')).to_have_class(re.compile(r'\bnow-playing\b'))
    expect(page.locator('#playback-error, #toasts [role="alert"]')).to_have_count(0)
    root = Path(__file__).resolve().parents[2] / 'src/yt_playlist/web/static'
    scripts, extension, separator, _ = STATIC_BUNDLES['home-shell.js']
    assert {'playback-status', 'playback-controls', 'player-card'}.issubset(scripts)
    shell = separator.join((root / (name + extension)).read_bytes() for name in scripts)
    assert loaded == {'home-shell.js': hashlib.sha256(shell).hexdigest(),
                      'tv.js': hashlib.sha256((root / 'tv.js').read_bytes()).hexdigest()}
    page.screenshot(path='/tmp/tuneconsole-1153-installed-extension-handoff.png')
