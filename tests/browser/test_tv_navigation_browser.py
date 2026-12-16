"""Real page navigation must retain the iframe's browsing context, not just its ID."""
import json

import pytest
from playwright.sync_api import expect
from tests.browser.playback_socket import mock_playback

from tests.browser.test_tv_browser import store, tv_ui
from tests.browser.tv_support import MODEL, publish_pool
from yt_playlist.rec import home_prepared


def start_tv(page, live_app, store):
    publish_pool(store, live_app, 60)
    page.goto(live_app + '/#tv')
    page.get_by_role('button', name='Play TV', exact=True).click()
    page.wait_for_function(f'{MODEL}.playing')
    page.frame_locator('.tv-player iframe').get_by_text('Controlled YouTube player boundary').wait_for()
    page.evaluate('''window.originalTvPlayer = window.tvPlayer;
        window.originalTvFrame = document.querySelector('.tv-player iframe');
        window.originalTvFrame.contentWindow.sessionMarker = 'still-connected';
        window.tvPlayer.position = 37;''')


def assert_same_player(page):
    assert page.evaluate('''window.tvPlayer === window.originalTvPlayer &&
        document.querySelector('.tv-player iframe') === window.originalTvFrame &&
        window.originalTvFrame.contentWindow.sessionMarker === 'still-connected' ''')
    assert page.evaluate(f'{MODEL}.playing && window.tvPlaybackControls.active()')
    assert not page.evaluate('window.tvCalls.some(call => call[0] === "destroy")')


def clear_mix_preparation(store):
    assert all(store.rec_proposals.get_proposals(surface) is None
               for surface in ('home_prepared', 'home_tuned', 'home_choice'))


def assert_live_mix_offers_without_preparation(page, store):
    assert store.rec_proposals.get_proposals('home_prepared') is None
    board = page.locator('#home-mode-cards')
    expect(board).to_have_count(1)
    # Home assembles usable cards live even without the retired saved menus.
    # Verify actual song selections and play controls, rather than placeholders.
    expect(board.locator('.gen-card:not(.fresh-pool)')).to_have_count(4)
    expect(board.locator('.gen-card.fresh-pool')).to_have_count(0)
    bodies = board.locator('.gen-card-body')
    expect(bodies).to_have_count(4)
    for body in bodies.all():
        tracks = json.loads(body.get_attribute('data-tracks'))
        assert tracks and all(track.get('recording_id') or track.get('video_id') for track in tracks)
        expect(body.locator('.gen-play')).to_be_enabled()




@pytest.mark.parametrize('width', [1440])
def test_tv_survives_pages_controls_history_and_return_to_tv(page, live_app, tv_ui, store, width):
    stylesheets = []
    page.on('request', lambda request: stylesheets.append(request.url.split('?')[0])
            if request.resource_type == 'stylesheet' else None)
    page.set_viewport_size({'width': width, 'height': 1000})
    start_tv(page, live_app, store)
    playlist = page.evaluate(f'{MODEL}.playlistId')
    nav = page.locator('.topbar')
    for name in ('Playlists', 'Artists', 'Albums', 'Charts'):
        nav.get_by_role('link', name=name, exact=True).click()
        expect(page.locator('main h1')).to_have_text(name)
        assert_same_player(page)
        expect(page.locator('.tv-home')).to_be_hidden()
        expect(page.locator('.tv-backdrop')).to_be_hidden()
        expect(nav.get_by_role('link', name=name, exact=True)).to_have_class('active')
        expect(page.locator('.global-now-playing .hs-source')).to_have_text('Back to TV')
        expect(page.locator('.account-health, #account-health-slot')).to_have_count(0)
    assert page.evaluate('window.tvPlayer.position') == 37
    controls = page.locator('.global-now-playing')
    controls.get_by_role('button', name='Pause', exact=True).click()
    page.wait_for_function(f'!{MODEL}.playing')
    controls.get_by_role('button', name='Play', exact=True).click()
    page.wait_for_function(f'{MODEL}.playing')
    controls.get_by_role('button', name='Next / skip', exact=True).click()
    page.wait_for_function('window.tvPlayer.id === "visual00001"')
    page.evaluate('window.tvPlayer.options.events.onStateChange({data:0,target:window.tvPlayer})')
    page.wait_for_function('window.tvPlayer.id === "visual00002"')
    # Back/Forward must replace page content without replacing the document.
    page.evaluate('history.back()')
    expect(page.locator('main h1')).to_have_text('Albums')
    assert_same_player(page)
    page.evaluate('history.forward()')
    expect(page.locator('main h1')).to_have_text('Charts')
    assert_same_player(page)
    # Re-enter Home while its formerly populated mix preparation is missing.
    # A running TV session and its normal tab must survive that transition.
    clear_mix_preparation(store)
    nav.get_by_role('link', name='Home', exact=True).click()
    assert_live_mix_offers_without_preparation(page, store)
    expect(page.locator('.account-health, #account-health-slot')).to_have_count(0)
    expect(page.locator('.dash-tv-dot')).to_be_visible()
    expect(page.get_by_role('tab', name='TV', exact=True)).to_have_attribute('aria-description', 'TV is playing')
    expect(page.locator('.dash-tv-dot')).to_have_css('background-color', 'rgb(57, 135, 229)')
    assert_same_player(page)
    expect(controls.locator('.hs-source')).to_be_in_viewport()
    controls.locator('.hs-source').click()
    expect(page.locator('.tv-player iframe')).to_be_visible()
    expect(page.locator('.tv-backdrop')).to_be_visible()
    expect(page.locator('.dash-tv-dot')).to_be_hidden()
    assert_same_player(page)
    assert page.evaluate(f'{MODEL}.playlistId') == playlist
    assert page.evaluate('window.tvPlayer.id') == 'visual00002'
    assert stylesheets == [live_app + '/static/app-styles.css']
    expect(page.locator('head link[rel="stylesheet"]')).to_have_count(1)
    expect(page.locator('.tv-film[aria-current="true"]')).to_have_attribute('aria-label', 'Now playing: Video 2')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.wait_for_function('''() => {
        const player = document.querySelector('.tv-home').getBoundingClientRect();
        const slot = document.querySelector('.tv-slot').getBoundingClientRect();
        return Math.abs(player.x - slot.x) < 1 && Math.abs(player.y - slot.y) < 1 &&
            Math.abs(player.width - slot.width) < 1 && player.height > 220;
    }''')




def test_failed_page_navigation_leaves_tv_running_and_can_be_retried(page, live_app, tv_ui, store):
    start_tv(page, live_app, store)
    page.route('**/playlists', lambda route: route.fulfill(status=503, body='Unavailable'))
    with page.expect_response('**/playlists') as failed:
        page.locator('.topbar').get_by_role('link', name='Playlists', exact=True).click()
    assert failed.value.status == 503
    expect(page.locator('main')).not_to_have_attribute('aria-busy', 'true')
    expect(page.locator('#toasts [role="alert"]')).to_have_count(0)
    expect(page).to_have_url(live_app + '/#tv')
    assert_same_player(page)
    page.unroute('**/playlists')
    expect(page.locator('main h1')).to_have_text('Playlists', timeout=10000)
    expect(page.locator('#navigation-error')).to_have_count(0)
    assert_same_player(page)


@pytest.mark.parametrize('other_tab', ['absent', 'playing'])
def test_tv_mix_navigation_native_audio_and_explicit_handoff(page, live_app, tv_ui, store, other_tab):
    """Real navigation/card/controls; external player observations are controlled."""
    page.set_viewport_size({'width': 1440, 'height': 1000})
    iid = store.accounts.get_accounts()[0].id
    pid = store.playlists.upsert_playlist(iid, 'PLMIX', 'More of what you love', 1, 'mix', 1)
    track = store.tracks.upsert_track('mix-song', 'Mix song', 'Mix artist', 'Album', 200, 1)
    store.playlists.set_playlist_tracks(pid, [track])
    # Native playback requires the current local order to have a confirmed
    # YouTube copy. A bare source snapshot now uses the ordinary queue API.
    store.youtube.accept_confirmed_remote_edit(pid, {
        'title': 'More of what you love', 'trackCount': 1,
        'tracks': [{'videoId': 'mix-song', 'title': 'Mix song',
                    'artists': [{'name': 'Mix artist'}], 'setVideoId': 'mix-occurrence'}],
    })
    assert store.youtube.playback_plan(pid)['provider_id'] == 'PLMIX'
    audio = {'video_id': 'other-song', 'title': 'Other song', 'artist': 'Other artist',
             'paused': other_tab != 'playing', 'snapshot_age': 0, 'position': 12, 'duration': 180,
             'source': None}
    status = {'connected': True, 'now_playing': None if other_tab == 'absent' else audio}
    push = mock_playback(page, status)

    def takeover(route):
        audio['paused'] = True
        if status['now_playing']:
            status['now_playing']['paused'] = True
        push()
        route.fulfill(json={'ok': True})

    page.route('**/home/tv/takeover', takeover)
    start_tv(page, live_app, store)
    card = page.locator('.global-now-playing')
    expect(card.locator('.hs-now-title')).to_have_text('Video 0')
    page.evaluate('url => location.assign(url)', f'{live_app}/playlist/{pid}')
    expect(page.get_by_role('heading', name='More of what you love', exact=True)).to_be_visible()
    assert_same_player(page)
    expect(card.locator('.hs-source')).to_have_text('Back to TV')
    expect(card.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    # Native buffering is neither a pause nor permission to advance its clock.
    page.evaluate('''window.tvPlayer.state = 3;
        window.tvPlayer.options.events.onStateChange({data:3,target:window.tvPlayer})''')
    expect(card.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    position = page.evaluate('window.playbackStatus.progress().position')
    page.wait_for_timeout(200)
    assert page.evaluate('window.playbackStatus.progress().position') == position
    page.evaluate('''window.tvPlayer.state = 1;
        window.tvPlayer.options.events.onStateChange({data:1,target:window.tvPlayer})''')
    card.locator('.hs-source').click()
    expect(page.locator('.tv-player iframe')).to_be_visible()
    assert_same_player(page)
    page.evaluate('url => location.assign(url)', f'{live_app}/playlist/{pid}')
    expect(page.get_by_role('heading', name='More of what you love', exact=True)).to_be_visible()
    # A later native Play in a different Music tab supersedes retained TV.
    status['now_playing'] = {**audio, 'paused': False}
    push()
    expect(card.locator('.hs-now-title')).to_have_text('Other song')
    expect(card.locator('.hs-source')).to_have_count(0)
    expect(card.get_by_role('button', name='Pause', exact=True)).to_be_visible()
    assert page.evaluate('window.tvPlayer.state') == 2
    assert not page.evaluate('window.tvPlaybackControls.active()')
    assert page.evaluate('window.playbackStatus.progress().videoId') == 'other-song'
    commands = []
    page.route('**/now-playing/toggle?*', lambda route: (commands.append(route.request.url),
               route.fulfill(json={'ok': True, 'paused': True})))
    card.get_by_role('button', name='Pause', exact=True).click()
    page.wait_for_function('!Alpine.$data(document.querySelector(".global-now-playing")).toggling')
    assert len(commands) == 1 and 'videoId=other-song' in commands[0]
    # Returning to TV is navigation only. Explicit selection reacquires it.
    page.evaluate('url => location.assign(url)', live_app + '/#tv')
    expect(page.locator('.tv-player iframe')).to_be_visible()
    assert not page.evaluate('window.tvPlaybackControls.active()')
    page.get_by_role('button', name='Now playing: Video 0', exact=True).click()
    page.wait_for_function('window.tvPlaybackControls.active() && window.tvPlayer.state === 1')
    status['now_playing']['paused'] = True
    page.evaluate('url => location.assign(url)', f'{live_app}/playlist/{pid}')
    expect(page.get_by_role('heading', name='More of what you love', exact=True)).to_be_visible()
    plays = []

    def play_mix(route):
        plays.append(route.request.post_data_json)
        status['now_playing'] = {**audio, 'video_id': 'mix-song', 'title': 'Mix song',
                                 'artist': 'Mix artist', 'paused': False, 'playlist_ytm_id': 'PLMIX',
                                 'source': {'kind': 'playlist', 'url': f'/playlist/{pid}',
                                            'title': 'More of what you love', 'external': False}}
        push()
        route.fulfill(json={'ok': True})

    page.evaluate('''() => {
        const originalFetch = window.fetch.bind(window);
        window.tvStateAtPlayRequest = null;
        window.fetch = (input, init) => {
            const url = typeof input === 'string' ? input : input?.url || '';
            if (url === '/play' || url.endsWith('/play')) window.tvStateAtPlayRequest = window.tvPlayer?.state ?? null;
            return originalFetch(input, init);
        };
    }''')
    page.route(f'{live_app}/play', play_mix)
    with page.expect_response(lambda response: response.url == f'{live_app}/play'
                              and response.request.method == 'POST') as play_response:
        page.locator('.pl-actions').get_by_role('button', name='Play', exact=True).click()
    assert play_response.value.ok
    assert page.evaluate('window.tvStateAtPlayRequest') == 2
    expect(card.locator('.hs-now-title')).to_have_text('Mix song')
    expect(card.locator('.hs-now-artist')).to_have_text('Mix artist')
    expect(card.locator('.hs-source')).to_have_count(0)
    expect(page.locator('.pl-actions').get_by_role('button', name='Pause', exact=True)).to_be_visible()
    assert plays == [{'url': 'https://music.youtube.com/watch?v=mix-song&list=PLMIX'}]
    assert not page.evaluate('window.tvPlaybackControls.active()')
    expect(page.locator('#toasts [role="alert"], #playback-error')).to_have_count(0)
