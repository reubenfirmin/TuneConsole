"""Exercise both directions through the installed extension and open app."""
import pytest
from playwright.sync_api import expect

from tests.browser.test_extension_lifecycle_browser import installed_bridge, _music, _sample, _plays  # noqa: F401
from yt_playlist.integrations.youtube_music_sdk import bridge_client

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('brand', ['', 'brand-A'])
def test_player_thumb_changes_and_app_actions(installed_bridge, brand):
    h = installed_bridge
    owner, other = (h.brand, h.main) if brand else (h.main, h.brand)
    h.clients[owner] = bridge_client(brand or None, h.bridge)
    if not brand:
        render = h.music_content['render']
        h.music_content['render'] = lambda: render().replace("|| 'brand-A'", "|| ''")
    first, second = 'thumbs00001', 'thumbs00002'
    for video, title in [(first, 'First song'), (second, 'Second song')]:
        h.store.tracks.upsert_track(video, title, 'Recording artist', duration_s=30)
    music = _music(h, '?v=' + first + '&playing=true&audible=true')
    _sample(h, music)
    h.eventually(lambda: len(_plays(h)) == 1)
    app = h.context.new_page()
    app.goto(h.worker.evaluate('TC_CONFIG.appOrigin') + '/artists')
    heart = app.locator('.global-now-playing .hs-heart')
    skull = app.locator('.global-now-playing .hs-skull')
    native = music.locator('ytmusic-player-bar ytmusic-like-button-renderer')
    expect(heart).to_be_enabled()
    heart.click()
    expect(native).to_have_attribute('like-status', 'LIKE')
    expect(native.locator('#button-shape-like button')).to_have_attribute('aria-pressed', 'true')
    assert h.store.tracks.item_rating(other, first) is None
    assert music.evaluate('fixture.clicks') == []
    assert len([r for r in h.requests if '/like/like' in r['url']]) == 1

    # No fetch, probe or player event to signal the rating change.
    music.evaluate("video.pause()")
    h.eventually(lambda: h.bridge.now_playing.get('paused'))
    music.evaluate("fixture.setRating('INDIFFERENT')")
    expect(heart).to_have_attribute('aria-pressed', 'false')
    music.evaluate("""rating.querySelector('#button-shape-dislike button').setAttribute('aria-pressed', 'true')""")
    expect(skull).to_have_attribute('aria-pressed', 'true')
    music.evaluate("""rating.querySelector('#button-shape-dislike button').setAttribute('aria-pressed', 'false')""")
    expect(skull).to_have_attribute('aria-pressed', 'false')
    assert h.store.tracks.item_rating(owner, first)['status'] == 'INDIFFERENT'
    assert len(_plays(h)) == 1

    music.evaluate("""async () => {
        fixture.videoId = 'thumbs00002'; fixture.title = 'Second song';
        fixture.setBar(); fixture.setRating(); fixture.setMedia();
        const replacement = rating.cloneNode(true);
        replacement.data = rating.data;
        rating.replaceWith(replacement);
        await video.play();
    }""")
    _sample(h, music)
    h.eventually(lambda: h.bridge.now_playing.get('video_id') == second)
    native.evaluate("el => el.setAttribute('like-status', 'LIKE')")
    expect(heart).to_have_attribute('aria-pressed', 'true')
    assert h.store.tracks.item_rating(owner, second)['status'] == 'LIKE'
    assert h.store.tracks.item_rating(owner, first)['status'] == 'INDIFFERENT'
    # The player advances immediately, even when the app rating request waits.
    held = []
    app.route('**/track/recording/*/rating', lambda route: held.append(route)
              if route.request.method == 'POST' else route.continue_())
    music.evaluate("id => fixture.prepareNext(id)", second + '-next')
    skull.click()
    h.eventually(lambda: h.bridge.now_playing.get('video_id') == second + '-next' and held)
    held[0].continue_()
    h.eventually(lambda: any(r['url'].endswith('/like/dislike') and r['body']['target']['videoId'] == second
                             for r in h.requests))
    assert music.evaluate('fixture.clicks') == []
    assert music.evaluate('fixture.watchCommands.map(w => w.videoId)') == [second + '-next']
    assert h.store.tracks.item_rating(owner, second)['status'] == 'DISLIKE'
    assert h.store.tracks.item_rating(other, second) is None


def test_rating_mirror_requires_current_account_and_target(installed_bridge):
    h = installed_bridge
    music = _music(h, '?v=bound000001&playing=true')
    _sample(h, music)
    h.eventually(lambda: len(_plays(h)) == 1)
    music.evaluate("""window.observed = [];
        window.addEventListener('message', e => {
            if (e.data.__tcCuration) observed.push(e.data.__tcCuration);
        })""")
    for video, brand, status in [('wrong000001', 'brand-A', 'LIKE'), ('bound000001', '', 'LIKE'),
                                 ('bound000001', 'brand-A', 'DISLIKE'), ('bound000001', 'brand-A', 'INDIFFERENT')]:
        h.bridge.send_control({'type': 'rate-song', 'videoId': video, 'rating': status,
                               'context': {'client': {'clientName': 'WEB_REMIX'}, 'user': {'onBehalfOfUser': brand}}})
        h.eventually(lambda: any(r['body'].get('target', {}).get('videoId') == video and
                                 r['body']['context']['user']['onBehalfOfUser'] == brand and
                                 r['url'].endswith('/' + ('removelike' if status == 'INDIFFERENT' else status.lower()))
                                 for r in h.requests))
        h.worker.evaluate('() => tuneConsole.songRatings.tick()')
        expected = status if brand and video == 'bound000001' else 'INDIFFERENT'
        expect(music.locator('ytmusic-like-button-renderer')).to_have_attribute('like-status', expected)
        expect(music.locator('#button-shape-dislike button')).to_have_attribute(
            'aria-pressed', 'true' if expected == 'DISLIKE' else 'false')
    assert music.evaluate('observed') == []
    assert music.evaluate('fixture.clicks') == []


@pytest.mark.parametrize('use_request', [False, True])
def test_native_request_owns_optimistic_thumb_and_rebinding_is_passive(installed_bridge, use_request):
    h = installed_bridge
    music = _music(h, '?v=thumbs00001')
    _sample(h, music)
    music.evaluate("""window.observed = [];
        window.addEventListener('message', e => {
            if (e.data.__tcCuration) observed.push(e.data.__tcCuration);
        })""")
    music.route('**/youtubei/v1/like/like', lambda route: route.fulfill(status=403))
    music.evaluate("""async useRequest => {
        fixture.setRating('LIKE');
        const url = new URL('/youtubei/v1/like/like', location.href);
        const init = {method: 'POST', body: JSON.stringify({target: {videoId: fixture.videoId}})};
        await (useRequest ? fetch(new Request(url, init)) : fetch(url, init));
    }""", use_request)
    music.wait_for_function('observed.some(e => e.httpStatus === 403)')
    music.evaluate("""fixture.videoId = 'thumbs00002';
        rating.setAttribute('like-status', 'DISLIKE')""")
    _sample(h, music)
    music.evaluate("fixture.setBar(); fixture.setRating('LIKE')")
    _sample(h, music)
    music.evaluate("fixture.brand = ''; fixture.setRating('DISLIKE')")
    _sample(h, music)
    music.evaluate("fixture.known = false; fixture.setRating('LIKE')")
    _sample(h, music)
    music.evaluate("fixture.known = true; fixture.setRating('INDIFFERENT')")
    _sample(h, music)
    music.locator('#button-shape-dislike button').click()
    music.wait_for_function("observed.some(e => e.httpStatus === 200)")
    _sample(h, music)
    h.eventually(lambda: (h.store.tracks.item_rating(h.main, 'thumbs00002') or {}).get('status') == 'DISLIKE')
    assert music.evaluate('observed.map(e => [e.phase, e.success])') == [['settled', False], ['settled', True]]
    assert h.store.tracks.item_rating(h.brand, 'thumbs00001') is None
    assert h.store.tracks.item_rating(h.brand, 'thumbs00002') is None
