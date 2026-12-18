"""TV's real preparation flow, with the external YouTube player boundary controlled."""
import pytest
from tests.derived_rating_support import seed_like
from playwright.sync_api import expect

from tests.conftest import FakeClient
from tests.home_fixture_support import browser_store as store, returning_listener
from tests.onboarding_support import publish_personal_mix
from yt_playlist.rec import account_growth, tv, tv_artwork
from yt_playlist.util.matching import search_squash
from tests.browser.quiet_action_support import (  # noqa: F401 - shared evidence fixture
    DIAGNOSTIC, action_evidence, assert_quiet_action,
)


@pytest.fixture
def tv_ui(store, live_app, page, monkeypatch):
    # Prior Vibes use retains the earlier TV destination, including while its
    # pool refreshes. Keep the first TV draw so queue identity is deterministic.
    returning_listener(store, 'mixes', 'vibes', now=1)
    seeds = publish_personal_mix(store, now=1)
    for seed in seeds:
        seed_like(store, seed['key'], 1)
    store.settings.set_setting('last_sync_at', '1')
    store.settings.set_setting('onboard_dismissed', '1')
    searches, api_loads, errors, created = [], [], [], []
    remote = {}
    # live_app supplies a fresh client per request. Keep remote playlist IDs
    # unique across those instances, just as the actual account does.
    def create(self, title, description):
        pid = f'PL_TV_{len(created)}'
        created.append(pid)
        self.created.append((pid, title, description))
        self._tracks[pid] = []
        remote[pid] = {'title': title, 'description': description, 'tracks': self._tracks[pid]}
        return pid
    monkeypatch.setattr(FakeClient, 'create_playlist', create)
    original_read, original_add = FakeClient.get_playlist, FakeClient.add_playlist_items
    def read(self, pid, limit=None):
        if pid not in remote:
            return original_read(self, pid, limit)
        detail = remote[pid]
        tracks = detail['tracks']
        return {**detail, 'tracks': list(tracks[:limit] if limit is not None else tracks),
                'trackCount': len(tracks)}
    def add(self, pid, videos, **kwargs):
        self._tracks[pid] = remote[pid]['tracks']
        self._catalog.update({t['video_id']: {'videoId': t['video_id'], 'title': t['title'],
            'artists': [{'name': t['artist']}]} for t in (tv.cached(store) or {}).get('items', [])})
        return original_add(self, pid, videos, **kwargs)
    monkeypatch.setattr(FakeClient, 'get_playlist', read)
    monkeypatch.setattr(FakeClient, 'add_playlist_items', add)
    monkeypatch.setattr(tv_artwork, 'prepare', lambda *args: False)
    def search(self, query, filter='songs'):
        searches.append((query, filter))
        return [{'videoId': f'visual{i:05}', 'title': f'Prepared {i} (Visualizer)',
                 'artists': [{'name': 'Artist'}], 'duration_seconds': 200,
                 'thumbnails': [{'url': live_app + f'/static/favicon.svg?tv={i}', 'width': 100}]} for i in range(4)]
    monkeypatch.setattr(FakeClient, 'search', search)
    while tv.prepare(store, FakeClient(), 1):
        pass
    store.discovery.upsert_discovered_artist('Artist', 1, [], [], live_app + '/tv-artist.svg', 1)
    store.rec_proposals.put_proposals(tv_artwork.SURFACE, {
        search_squash('Artist'): {'images': [live_app + '/tv-artist.svg'], 'retry_at': 86401, 'at': 1}}, 1)
    searches.clear()
    page.route('**/tv-artist.svg', lambda route: route.fulfill(content_type='image/svg+xml', body='''
      <svg xmlns="http://www.w3.org/2000/svg" width="900" height="700"><defs><linearGradient id="a"><stop stop-color="#187a7b"/><stop offset="1" stop-color="#ba496c"/></linearGradient></defs><path fill="url(#a)" d="M0 0h900v700H0z"/><circle cx="450" cy="300" r="180" fill="#201a3e"/><path d="M160 700q290-440 580 0" fill="#201a3e"/></svg>'''))
    page.route('**/home/tv/takeover', lambda route: route.fulfill(json={'ok': True}))
    def player_api(route):
        api_loads.append(route.request.url)
        route.fulfill(content_type='application/javascript', body='''
          window.tvCalls = [];
          window.YT = {Player: class {
            constructor(mount, options) {
              this.options = options; this.id = options.videoId; this.position = 0; this.state = 2;
              const frame = document.createElement('iframe'); frame.title = 'YouTube video player';
              frame.srcdoc = '<p>Controlled YouTube player boundary</p>';
              mount.replaceWith(frame); this.frame = frame; window.tvPlayer = this;
              queueMicrotask(() => options.events.onReady({target:this}));
            }
            getCurrentTime() { return this.position; }
            getDuration() { return 200; }
            getPlayerState() { return this.state; }
            playVideo() {
              if (window.tvEndBeforePlay) {
                window.tvEndBeforePlay = false;
                this.state = 0; this.options.events.onStateChange({data:0,target:this});
              }
              this.state = 1; window.tvCalls.push(['play', this.id]); this.options.events.onStateChange({data:1,target:this});
            }
            pauseVideo() { this.state = 2; window.tvCalls.push(['pause', this.id]); this.options.events.onStateChange({data:2,target:this}); }
            loadVideoById(id, start = 0) { this.id = id; this.position = start; window.tvCalls.push(['load', id, start]); this.playVideo(); }
            destroy() { window.tvCalls.push(['destroy', this.id]); this.frame.remove(); }
          }};
          window.onYouTubeIframeAPIReady();
        ''')
    page.route('https://www.youtube.com/iframe_api', player_api)
    page.on('pageerror', lambda error: errors.append(str(error)))
    yield searches, api_loads
    assert not errors


@pytest.mark.parametrize('entry', ['direct', 'mix-tapes'])
def test_tv_settings_is_visible_beside_the_tabs_without_long_play(page, live_app, store, entry):
    returning_listener(store, 'mixes', 'vibes', now=1)
    store.settings.set_setting('last_sync_at', '1')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.route('https://**', lambda route: route.abort())
    if entry == 'direct':
        page.goto(live_app + '/?panel=tv#tv')
    else:
        page.goto(live_app + '/?panel=directions#directions')
        expect(page.get_by_role('tab', name='Mix tapes')).to_have_attribute('aria-selected', 'true')
        page.get_by_role('tab', name='TV', exact=True).click()

    tab = page.get_by_role('tab', name='TV', exact=True)
    expect(tab).to_have_attribute('aria-selected', 'true')
    control = page.get_by_role('button', name='Adjust TV parameters')
    expect(control).to_be_visible()
    expect(page.locator('link[href*="/album-choices.css"]')).to_have_count(0)
    assert control.locator('svg').evaluate('icon => getComputedStyle(icon).stroke') != 'none'
    nav, button = page.get_by_role('tablist', name='Home areas').bounding_box(), control.bounding_box()
    assert button['x'] >= nav['x'] + nav['width']
    assert abs((button['y'] + button['height'] / 2) - (nav['y'] + nav['height'] / 2)) < 2
    control.click()
    expect(page.get_by_role('dialog', name='TV parameters')).to_be_visible()






@pytest.mark.parametrize('failure', ['503'])
def test_tv_recovers_readiness_while_the_tab_stays_open(page, live_app, tv_ui, failure):
    _searches, api_loads = tv_ui
    reads, failed, writes = [], [], []

    def status(route):
        reads.append(route.request)
        if len(reads) > 1:
            route.continue_()
        elif failure == '503':
            route.fulfill(status=503, body='Controlled readiness failure')

    page.route('**/home/tv', status)
    page.on('requestfailed', lambda request: failed.append(request.url))
    page.on('request', lambda request: writes.append(request.url)
            if request.method == 'POST' and '/home/tv' in request.url else None)
    page.goto(live_app + '/#tv')
    expect(page.get_by_role('heading', name='Music worth watching')).to_be_visible()
    expect(page.get_by_role('button', name='Play TV')).to_be_visible(timeout=15000)
    expect(page.get_by_role('button', name='Play TV')).to_be_enabled()
    assert len(reads) == 2 and not writes and not api_loads
    if failure == 'stalled':
        assert live_app + '/home/tv' in failed


def test_tv_cancels_readiness_when_leaving_the_tab(page, live_app, tv_ui):
    reads = []

    def status(route):
        reads.append(route.request)
        if len(reads) > 1:
            route.continue_()

    page.route('**/home/tv', status)
    with page.expect_request(live_app + '/home/tv'):
        page.goto(live_app + '/#tv')
    with page.expect_event('requestfailed', lambda request: request.url == live_app + '/home/tv'):
        page.get_by_role('tab', name='Mix tapes', exact=True).click()
    expect(page.locator('.tv-home')).to_be_hidden()
    page.wait_for_timeout(2200)
    assert len(reads) == 1

    page.get_by_role('tab', name='TV', exact=True).click()
    expect(page.get_by_role('button', name='Play TV')).to_be_visible()
    assert len(reads) == 2


@pytest.mark.parametrize('outcome', ['recovers', 'unavailable', 'release', 'pause', 'next'])
def test_tv_first_video_rejected_before_audio_handoff(page, live_app, tv_ui, outcome):
    def reject_before_takeover(route):
        page.evaluate('''outcome => {
            const p = window.tvPlayer;
            const reject = () => p.options.events.onError({data:150, target:p});
            const play = p.playVideo.bind(p);
            // A bare Play on the rejected embed never reaches Playing.
            p.playVideo = () => {
                if (p.id !== "visual00000" || window.tvCalls.some(c => c[0] === 'load')) {
                    if (p.id === "visual00000" && outcome === "unavailable") reject();
                    else play();
                } else window.tvCalls.push(['stalled', p.id]);
            };
            reject();
            reject();
            if (outcome === "release") window.tvPlaybackControls.release();
            if (outcome === "pause") window.tvPlaybackControls.command("pause");
            if (outcome === "next") window.tvPlaybackControls.command("next");
        }''', outcome)
        assert not page.evaluate('window.tvPlaybackControls.active()')
        assert not page.evaluate('window.tvCalls.some(c => ["play", "load", "stalled"].includes(c[0]))')
        route.fulfill(json={'ok': True})

    page.route('**/home/tv/takeover', reject_before_takeover, times=1)
    page.goto(live_app + '/#tv')
    with page.expect_response(live_app + '/home/tv/takeover'):
        page.get_by_role('button', name='Play TV', exact=True).click()
    expect(page.locator('.tv-loading')).to_be_hidden()
    if outcome in ('release', 'pause'):
        assert page.evaluate('window.tvCalls') == [['pause', 'visual00000']]
        assert not page.evaluate('window.tvPlaybackControls.active()')
        return
    expected = 'visual00000' if outcome == 'recovers' else 'visual00001'
    loads = [] if outcome == 'next' else [['load', 'visual00000', 0]]
    if expected == 'visual00001':
        loads.append(['load', expected, 0])
    assert page.evaluate('window.tvCalls') == [*loads, ['play', expected]]
    assert page.evaluate('window.tvPlaybackControls.active() && window.tvPlayer.state === 1')
    expect(page.locator('.tv-film.is-current')).to_have_count(1)


def test_tv_late_error_preserves_progress_and_only_retries_a_stalled_video(page, live_app, tv_ui):
    page.goto(live_app + '/')
    page.get_by_role('tab', name='TV', exact=True).click()
    page.get_by_role('button', name='Play TV', exact=True).click()
    page.wait_for_function('window.tvPlayer?.state === 1')
    page.evaluate('''async () => {
        const p = window.tvPlayer;
        p.position = 3.157;
        const recovery = p.options.events.onError({data:150, target:p});
        p.position = 3.657;
        await recovery;
    }''')
    assert page.evaluate('window.tvCalls') == [['play', 'visual00000']]

    # A stall can also clear while the app waits for audio takeover.
    def recover_during_takeover(route):
        page.evaluate('window.tvPlayer.position = 4.3')
        route.fulfill(json={'ok': True})

    page.route('**/home/tv/takeover', recover_during_takeover, times=1)
    page.evaluate('window.tvPlayer.options.events.onError({data:150, target:window.tvPlayer})')
    assert page.evaluate('window.tvPlayer.position') == 4.3
    assert page.evaluate('window.tvCalls') == [['play', 'visual00000']]
    page.evaluate('window.tvPlayer.options.events.onError({data:150, target:window.tvPlayer})')
    assert page.evaluate('window.tvCalls') == [
        ['play', 'visual00000'], ['load', 'visual00000', 4.3], ['play', 'visual00000']]
    assert page.evaluate('window.tvPlayer.position') == 4.3
    page.evaluate('window.tvPlayer.options.events.onError({data:150, target:window.tvPlayer})')
    page.wait_for_function('window.tvPlayer.id === "visual00001"')
    assert page.evaluate('window.tvPlayer.position') == 0


@pytest.mark.parametrize('action', ['pause', 'release', 'next'])
def test_tv_late_error_respects_intervening_controls(page, live_app, tv_ui, action):
    page.goto(live_app + '/')
    page.get_by_role('tab', name='TV', exact=True).click()
    page.get_by_role('button', name='Play TV', exact=True).click()
    page.wait_for_function('window.tvPlayer?.state === 1')
    page.evaluate('''async action => {
        const p = window.tvPlayer;
        p.position = 3.193;
        const recovery = p.options.events.onError({data:150, target:p});
        if (action === "pause") p.pauseVideo();
        if (action === "release") window.tvPlaybackControls.release();
        if (action === "next") Alpine.$data(document.querySelector(".tv-home")).next();
        await recovery;
    }''', action)
    if action == 'next':
        page.wait_for_function('window.tvPlayer.id === "visual00001"')
        assert page.evaluate('window.tvCalls') == [
            ['play', 'visual00000'], ['load', 'visual00001', 0], ['play', 'visual00001']]
    else:
        assert page.evaluate('window.tvCalls') == [['play', 'visual00000'], ['pause', 'visual00000']]


@pytest.mark.parametrize('width', [1440])
def test_tv_uses_prepared_pool_without_preview_and_shared_controls_own_video(page, live_app, tv_ui, width, store, monkeypatch):
    searches, api_loads = tv_ui
    # Supply an earned notice on the growth clock to exercise the layout shift.
    track = store.rec_query.library_songs()[0]
    account = store.accounts.get_accounts()[0].id
    store.history.record_play_event(account, track['key'], track['video_id'], 1)
    growth_view = account_growth.view
    monkeypatch.setattr(account_growth, 'view', lambda source, now, **kwargs:
                        growth_view(source, now + 86400, **kwargs))
    # Hold continuation at the network boundary so this checks Reset against the
    # initial saved draw. This journey does not establish refill history.
    page.route('**/home/tv/playlist/*/refill',
               lambda route: route.fulfill(status=202, json={'preparing': True}))
    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(live_app + '/')
    tabs = page.get_by_role('tab')
    labels = tabs.all_text_contents()
    assert labels.index('TV') == labels.index('Long play') + 1
    assert not searches and not api_loads
    page.get_by_role('tab', name='TV', exact=True).click()
    expect(page.get_by_role('button', name='Play TV', exact=True)).to_be_visible()
    expect(page.locator('.tv-home img, .tv-home ol')).to_have_count(0)
    assert not searches
    assert not api_loads
    expect(page.get_by_text('Up to 15 minutes per video', exact=True)).to_have_count(0)
    pending = []
    page.route('**/home/tv/play', lambda route: pending.append(route))
    page.get_by_role('button', name='Play TV', exact=True).click()
    expect(page.locator('.tv-loading')).to_be_visible()
    expect(page.locator('.tv-loading [data-loader-status]')).to_have_text('Generating TV session')
    expect(page.locator('.tv-loading .gen-node img')).to_have_count(3)
    page.wait_for_function('''() => [...document.querySelectorAll('.tv-loading .gen-node img')]
      .every(image => image.naturalWidth > 0)''')
    expect(page.locator('.tv-filmstrip')).to_be_hidden()
    expect(page.get_by_text('Saving your video playlist…', exact=True)).to_have_count(0)
    assert pending
    pending.pop().continue_()
    page.unroute('**/home/tv/play')
    expect(page.locator('.tv-player iframe')).to_be_visible()
    page.wait_for_function('window.tvCalls.some(call => call[0] === "play")')
    original_playlist = page.evaluate('Alpine.$data(document.querySelector(".tv-home")).playlistId')
    original_videos = ['visual00000', 'visual00001', 'visual00002']
    expect(page.locator('.tv-loading')).to_be_hidden()
    strip = page.get_by_role('navigation', name='TV playlist', exact=True)
    expect(strip.locator('button')).to_have_count(2)
    assert strip.inner_text().strip() == ''
    assert all(box['width'] <= 75 for box in (button.bounding_box() for button in strip.locator('button').all()))
    for thumbnail in strip.locator('.tv-film, .tv-film-art').all():
        box = thumbnail.bounding_box()
        assert box['width'] == pytest.approx(box['height'], abs=1)
    expect(strip.locator('[aria-current="true"]')).to_have_attribute('aria-label', 'Now playing: Prepared 0 (Visualizer)')
    expect(strip.get_by_role('button', name='Up next: Prepared 1 (Visualizer)', exact=True)).to_be_visible()
    expect(page.locator('body > .tv-backdrop')).to_be_visible()
    expect(page.locator('.tv-backdrop img')).to_have_attribute('src', live_app + '/tv-artist.svg')
    assert page.locator('.tv-backdrop').bounding_box() == {'x': 0, 'y': 0, 'width': width, 'height': 1000}
    assert len(api_loads) == 1
    frame = page.locator('.tv-player iframe').bounding_box()
    assert frame['width'] >= 200 and frame['height'] >= 200
    page.evaluate('window.tvPlayer.options.events.onStateChange({data:0,target:window.tvPlayer})')
    page.wait_for_function('window.tvCalls.some(call => call[0] === "load" && call[1] === "visual00001")')
    expect(strip.locator('button')).to_have_count(3)
    expect(strip.get_by_role('button', name='Up next: Prepared 2 (Visualizer)', exact=True)).to_be_visible()
    expect(page.locator('.global-now-playing .hs-now-title')).to_have_text('Prepared 1 (Visualizer)')
    page.locator('body').click(position={'x': 4, 'y': 4})
    page.keyboard.press('MediaPlayPause')
    page.wait_for_function('window.tvCalls.at(-1)[0] === "pause"')
    expect(page.locator('.tv-backdrop')).to_be_hidden()
    page.locator('.global-now-playing').get_by_role('button', name='Play', exact=True).click()
    page.wait_for_function('window.tvCalls.at(-1)[0] === "play"')
    page.locator('.global-now-playing').get_by_role('button', name='Next / skip', exact=True).click()
    page.wait_for_function('window.tvCalls.some(call => call[0] === "load" && call[1] === "visual00002")')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), page.evaluate("""[...document.querySelectorAll('body, main, #home, .home-dashboard, .dash-navigation, .dash-panel, .tv-home, .tv-theater, .tv-player, .tv-player iframe, .global-now-playing, .global-now-playing-slot')].map(el => [el.tagName,el.className,el.getBoundingClientRect().width,el.getBoundingClientRect().right,el.scrollWidth,el.clientWidth])""")
    continued = page.evaluate('({id: window.tvPlayer.id, calls: window.tvCalls.length})')
    page.get_by_role('tab', name='Mix tapes', exact=True).click()
    expect(page.locator('.tv-player iframe')).to_have_count(1)
    expect(page.locator('.tv-backdrop')).to_be_hidden()
    assert page.evaluate('({id: window.tvPlayer.id, calls: window.tvCalls.length})') == continued
    assert page.evaluate('window.tvPlaybackControls.active()')
    page.get_by_role('tab', name='TV', exact=True).click()
    expect(page.locator('.tv-player iframe')).to_be_visible()
    assert page.evaluate('Alpine.$data(document.querySelector(".tv-home")).playlistId') == original_playlist
    # Acknowledging the in-flow earned notice moves the TV slot. Keep the
    # playing iframe mounted and align it with the new slot without restarting.
    page.evaluate("Alpine.$data(document.querySelector('.home-growth')).refresh()")
    notice = page.locator('.growth-unlock-notice')
    expect(notice).to_be_visible()
    page.evaluate('window.noticePlayerFrame = document.querySelector(".tv-player iframe")')
    before_ack = page.locator('.tv-session').bounding_box()['y']
    unseen = page.evaluate('Alpine.$data(document.querySelector(".home-growth")).newNodes.length')
    assert unseen > 0
    for _ in range(unseen):
        notice.get_by_role('button', name='Mark as seen', exact=True).click()
    expect(notice).to_be_hidden()
    page.wait_for_function('''() => {
        const player = document.querySelector('.tv-session').getBoundingClientRect();
        const slot = document.querySelector('.tv-slot').getBoundingClientRect();
        return Math.abs(player.top-slot.top) < 1 && Math.abs(player.left-slot.left) < 1
            && Math.abs(player.width-slot.width) < 1;
    }''')
    assert page.locator('.tv-session').bounding_box()['y'] < before_ack
    assert page.evaluate('window.noticePlayerFrame === document.querySelector(".tv-player iframe")')
    assert page.evaluate('({id: window.tvPlayer.id, calls: window.tvCalls.length})') == continued
    assert page.evaluate('window.tvPlaybackControls.active()')
    # Reset is the explicit action that requests a fresh draw.
    page.get_by_role('button', name='Adjust TV parameters').click()
    page.get_by_role('dialog', name='TV parameters').get_by_role('button', name='Reset playlist', exact=True).click()
    page.wait_for_function('original => Alpine.$data(document.querySelector(".tv-home")).playlistId !== original', arg=original_playlist)
    returned_videos = page.evaluate('Alpine.$data(document.querySelector(".tv-home")).items.map(item => item.video_id)')
    assert returned_videos[0] != original_videos[0]
    assert set(returned_videos) - set(original_videos)
    expect(page.locator('.tv-filmstrip button')).to_have_count(2)
    assert len(api_loads) == 1
    assert not searches
    page.goto(live_app + '/playlists')
    if page.locator('.playlist-shortcut').filter(has_text='Generated').is_visible():
        page.locator('.playlist-shortcut').filter(has_text='Generated').click()
    # The persisted Generated playlist routes playback back into TV in this tab.
    launch = page.locator(f'.pl-play[title="Play on TV"][href="/?tv_playlist={original_playlist}#tv"]:visible')
    expect(launch).to_have_attribute('target', '_self')
    launch.click()
    expect(page.locator('.tv-player iframe')).to_be_visible()
    page.wait_for_function('window.tvPlayer.id === "visual00000" && window.tvPlaybackControls.active()')
    assert page.evaluate('Alpine.$data(document.querySelector(".tv-home")).playlistId') == original_playlist
    expect(page.locator('.global-now-playing .hs-now-title')).to_have_text('Prepared 0 (Visualizer)')
    expect(page.locator('.tv-session')).to_have_count(1)
    expect(page.locator('.tv-backdrop')).to_have_count(1)
    # Playlists was a new document; its first TV launch loads the API once.
    assert len(api_loads) == 2
    assert not searches
    expect(page.locator('#connection-error, #navigation-error')).to_have_count(0)








def test_tv_waits_for_audio_pause_confirmation_and_rejects_failed_takeover(page, live_app, tv_ui, action_evidence):
    import time

    pending = []
    page.route('**/home/tv/takeover', lambda route: pending.append(route))

    def next_takeover():
        deadline = time.monotonic() + 5
        while not pending and time.monotonic() < deadline:
            page.wait_for_timeout(10)
        assert pending, 'Expected /home/tv/takeover request'
        return pending.pop()

    page.goto(live_app + '/#tv')
    page.get_by_role('button', name='Play TV', exact=True).click()
    page.wait_for_function('window.tvPlayer')
    expect(page.locator('.tv-player iframe')).to_be_visible()
    first = next_takeover()
    assert page.evaluate('window.tvCalls') == []
    page.evaluate('window.tvPlaybackControls.release()')
    first.fulfill(json={'ok': True})
    page.wait_for_function('window.tvCalls.length === 1 && window.tvCalls[0][0] === "pause"')
    assert page.evaluate('window.tvCalls') == [['pause', 'visual00000']]
    assert not page.evaluate('window.tvPlaybackControls.active()')
    # The same mounted player can be resumed deliberately, but still requires
    # a fresh confirmed handoff before it plays.
    page.evaluate('void window.tvPlaybackControls.command("toggle")')
    next_takeover().fulfill(status=409, json={'error': DIAGNOSTIC})
    expect(page.get_by_role('status').filter(has_text='Couldn’t start this video. Press play to try again.')).to_be_visible()
    assert_quiet_action(page)
    page.screenshot(path=action_evidence + '.png')
    assert page.evaluate('window.tvCalls') == [['pause', 'visual00000']]
    page.evaluate('void window.tvPlaybackControls.command("toggle")')
    next_takeover().fulfill(json={'ok': True})
    page.wait_for_function('window.tvPlaybackControls.active() && window.tvCalls.at(-1)[0] === "play"')


def test_tv_modal_shows_saved_time_and_supports_genre_steering(page, live_app, store):
    returning_listener(store, 'vibes', now=1)
    store.settings.set_setting('last_sync_at', '1')
    store.settings.set_setting('onboard_dismissed', '1')
    store.settings.set_setting('tv_max_minutes', '10')
    house_tid = store.tracks.upsert_track('tv-house', 'House Song', 'House Artist', None, None)
    jazz_tid = store.tracks.upsert_track('tv-jazz', 'Jazz Song', 'Jazz Artist', None, None)
    store.tracks.set_track_genre(house_tid, 'House')
    store.tracks.set_track_genre(jazz_tid, 'Jazz')

    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.route('https://**', lambda route: route.abort())
    page.goto(live_app + '/?panel=tv#tv')
    expect(page.get_by_role('button', name='Adjust TV parameters')).to_be_visible()
    expect(page.locator('.tv-home img')).to_have_count(0)

    page.get_by_role('button', name='Adjust TV parameters').click()
    dialog = page.get_by_role('dialog', name='TV parameters')
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role('tab', name='Vibe', exact=True)).to_have_count(0)
    expect(dialog.locator('.fp-vibe-card')).to_have_count(0)
    expect(dialog.get_by_role('tab', name='Genre focus', exact=True)).to_be_visible()
    length_tab = dialog.locator('#tv-length-tab')
    expect(length_tab).to_be_visible()
    expect(length_tab.locator('.tv-length-badge')).to_have_text('10 min')
    expect(dialog.locator('.fp-footer')).to_contain_text('Max length: 10 min')

    # Update max video length and confirm saved readout updates on reopen.
    length_tab.click()
    expect(dialog.locator('#tv-length-panel .fp-intro')).to_contain_text('Currently set to 10 min.')
    slider = dialog.locator('#tv-max-minutes')
    max_step = int(slider.get_attribute('max'))
    slider.fill(str(max_step))
    with page.expect_response('**/home/tv') as length_reply:
        dialog.locator('#tv-length-panel').get_by_role('button', name='Apply', exact=True).click()
    assert length_reply.value.status == 200
    assert length_reply.value.json()['max_minutes'] is None
    expect(dialog).to_be_hidden()

    page.get_by_role('button', name='Adjust TV parameters').click()
    expect(dialog).to_be_visible()
    expect(dialog.locator('#tv-length-tab .tv-length-badge')).to_have_text('Unlimited')
    expect(dialog.locator('.fp-footer')).to_contain_text('Max length: Unlimited')

    # Steer genres in the Genre focus tab.
    dialog.get_by_role('tab', name='Genre focus', exact=True).click()
    dialog.get_by_role('searchbox', name='Find a genre for TV').fill('house')
    house_pill = dialog.locator('#tv-genres-panel .fp-genre-choice', has_text='House')
    expect(house_pill).to_be_visible()
    house_pill.click()
    with page.expect_response('**/home/tv') as genre_reply:
        dialog.locator('#tv-genres-panel').get_by_role('button', name='Apply genres', exact=True).click()
    assert genre_reply.value.status == 200
    assert genre_reply.value.json()['genres'] == ['house']
    expect(dialog).to_be_hidden()
    expect(page.locator('.tv-home img')).to_have_count(0)

    # Reopen and reset TV adjustments while retaining max length and Reset playlist button.
    page.get_by_role('button', name='Adjust TV parameters').click()
    expect(dialog).to_be_visible()
    expect(dialog.locator('#tv-genres-tab .fp-tab-dot')).to_be_visible()
    expect(dialog.get_by_role('button', name='Reset playlist', exact=True)).to_be_visible()
    with page.expect_response('**/home/tv') as reset_reply:
        dialog.get_by_role('button', name='Reset TV adjustments', exact=True).click()
    assert reset_reply.value.status == 200
    assert 'genres' not in reset_reply.value.json()
    expect(dialog.locator('#tv-genres-tab .fp-tab-dot')).to_be_hidden()
    expect(dialog.locator('#tv-length-tab .tv-length-badge')).to_have_text('Unlimited')
