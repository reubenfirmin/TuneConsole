"""Exercise inline artist setup against the real routes and an isolated YouTube fixture."""
import hashlib
import inspect
import json
from pathlib import Path
import time
from urllib.parse import urlsplit
from tests.browser.playback_socket import mock_playback
import pytest
import uvicorn
from playwright.sync_api import expect

from tests.browser_fixtures import _free_port
from tests.live_server import LiveServer
from tests.test_artist_start import Catalog, page as artist_page
from yt_playlist.web.app import create_app
from tests.browser.quiet_action_support import (  # noqa: F401 - shared evidence fixture
    action_evidence, assert_quiet_action, fail_action,
)


@pytest.fixture
def artist_flow_evidence(page, tmp_path):
    from yt_playlist.web.fao_static import HOME_SHELL_SCRIPTS

    root = Path(__file__).resolve().parents[2]
    static = root / 'src/yt_playlist/web/static'
    assets = {name: (static / name).read_bytes() for name in (
        'artist-start.js', 'account-growth.js', 'app-styles.css')}
    script_paths = [static / (name + '.js') for name in HOME_SHELL_SCRIPTS]
    paths = [root / name for name in (
        'src/yt_playlist/rec/artist_start.py',
        'src/yt_playlist/rec/onboarding.py',
        'src/yt_playlist/rec/account_growth.py',
        'src/yt_playlist/web/app.py',
        'src/yt_playlist/web/routes/home.py',
        'src/yt_playlist/web/routes/home_artist_start.py',
        'src/yt_playlist/web/routes/home_generation.py',
        'src/yt_playlist/web/routes/home_onboarding.py',
        'src/yt_playlist/web/templates/_partials/artist_playback.html',
        'src/yt_playlist/web/templates/artist_start.html',
        'src/yt_playlist/web/templates/home.html',
        'src/yt_playlist/web/templates/_partials/account_growth.html',
        'src/yt_playlist/web/templates/_partials/onboarding_start.html',
    )] + [static / name for name in assets] + script_paths + [Path(__file__).resolve()]
    assets['home-shell.js'] = b'\n;\n'.join(path.read_bytes() for path in script_paths)
    hashes = lambda: {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
                      for path in paths}
    report = {'status': 'incomplete', 'source_before': hashes(), 'served_assets': {},
              'loaded_create_app': str(Path(inspect.getsourcefile(create_app)).resolve())}
    assert Path(report['loaded_create_app']) == root / 'src/yt_playlist/web/app.py'

    def served(response):
        name = urlsplit(response.url).path.removeprefix('/static/')
        if name in assets:
            report['served_assets'].setdefault(name, []).append(
                {'status': response.status, 'sha256': hashlib.sha256(response.body()).hexdigest()})

    page.on('response', served)
    try:
        yield report
    finally:
        page.remove_listener('response', served)
        report['source_after'] = hashes()
        report['source_unchanged'] = report['source_before'] == report['source_after']
        (tmp_path / 'artist-first-listen-evidence.json').write_text(json.dumps(report, indent=2))
        if report.get('report_path'):
            target = Path(report['report_path'])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(report, indent=2))
        assert report['source_unchanged']
        if report['status'] == 'passed':
            assert report['served_assets'].keys() == assets.keys()
            for name, responses in report['served_assets'].items():
                assert all(response == {'status': 200, 'sha256': hashlib.sha256(assets[name]).hexdigest()}
                           for response in responses)


@pytest.fixture
def artist_app(store):
    identity = store.accounts.upsert_account('main', None, True)
    store.settings.set_setting('last_sync_at', '999')
    class SearchableCatalog(Catalog):
        def search(self, query, filter='songs', limit=8, ignore_spelling=False):
            return [{'resultType': 'artist', 'artist': row['name'], 'browseId': browse_id}
                    for browse_id, row in self._artists.items()
                    if filter in (None, 'artists') and query.casefold() in row['name'].casefold()][:limit]

    fake = SearchableCatalog()
    for index in range(8):
        fake._artists[f'UCartist{index}'] = artist_page('Artist ' + str(index), index, related=[
            {'title': 'Artist ' + str(other), 'browseId': f'UCartist{other}'}
            for other in range(8) if other != index])
        fake._artists[f'UCartist{index}']['thumbnails'] = [{'url': 'https://example.com/artist.jpg'}]
        # The controlled provider must be able to save and read back the same
        # songs it offered through artist browsing.
        for song in fake._artists[f'UCartist{index}']['songs']['results']:
            fake._catalog[song['videoId']] = song
    app = create_app(store, lambda: {identity: fake}, now_fn=lambda: 1000., background_work=False)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
    with LiveServer(server):
        yield f'http://127.0.0.1:{port}'


def _save_artists(page, base, count):
    for index in range(count):
        response = page.request.post(base + '/home/onboard/artists/select', data={
            'browse_id': f'UCartist{index}', 'selected': True})
        assert response.ok










@pytest.mark.parametrize('width', [1440])
@pytest.mark.parametrize('catalog_state', ['empty'])
def test_required_picker_suggestions_spotify_draft_and_first_listen(
        artist_app, store, page, width, catalog_state, tmp_path, artist_flow_evidence, pytestconfig):
    artifacts = Path(pytestconfig.getoption('--output'))
    artifacts.mkdir(parents=True, exist_ok=True)
    artist_flow_evidence['report_path'] = str(artifacts / 'artist-first-listen-evidence.json')
    if catalog_state in ('partial_history', 'incidental_live', 'unread_albums'):
        from tests.test_artist_start import EmptyLibraryCatalog
        from tests.sync_support import sync_all

        fake = EmptyLibraryCatalog()
        fake.albums_readable = catalog_state != 'unread_albums'
        with store._lock:
            store.settings.delete_setting('last_sync_at')
            outcome = sync_all(store, {1: fake}, 1000.)
        assert outcome['status'] == 'partial'
        assert store.settings.get_setting('last_sync_at') is None
        assert set(dict(store.history.recent_plays_with_ts())) == {'one past song|past artist'}
        if catalog_state == 'incidental_live':
            for index in range(5):
                store.history.record_play_event(1, f'incidental {index}|past artist', f'incidental-{index}', 900. + index)
    artist_flow_evidence['catalog_state'] = catalog_state
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.route('https://example.com/**', lambda route: route.fulfill(
        path='tests/browser/fixtures/tiny.png', content_type='image/png'))
    remote = {'connected': True, 'now_playing': None}
    push = mock_playback(page, remote)

    def start_video(route):
        remote['now_playing'] = {'video_id': 'song00', 'playback_id': 'artist-first-set',
                                 'paused': False, 'output_ready': True, 'snapshot_age': 0}
        push()
        route.fulfill(json={'ok': True, 'playback_id': 'artist-first-set'})

    page.route(f'{artist_app}/play', start_video)
    page.route('**/home/tv/takeover', lambda route: route.fulfill(json={'ok': True}))
    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(artist_app)
    from tests.browser.welcome_support import dismiss_welcome
    dismiss_welcome(page)
    expect(page.get_by_role('heading', name='Start with songs or artists you love.')).to_be_visible()
    expect(page.get_by_role('tab', name='On air', exact=True)).to_have_count(0)
    expect(page.get_by_role('region', name='Festival roadmap', exact=True)).to_be_visible()
    expect(page.locator('.festival-intro-sub')).to_have_text('Choose your songs and artists')
    expect(page.locator('.arrival-progress')).to_be_hidden()
    expect(page.locator('.artist-start .artist-start-primary:visible')).to_have_count(0)
    assert page.locator('.setup-listening > [data-onboarding-artists]').count() == 1
    assert page.locator('.artist-start').evaluate('el => el.getBoundingClientRect().top >= document.querySelector(".festival-intro").getBoundingClientRect().bottom')
    page.screenshot(path=tmp_path / f'artist-in-festival-{catalog_state}-{width}.png', full_page=True)
    page.locator('button.festival-first-set').click()
    page.locator('#artist-start-search').click()
    search = page.get_by_role('searchbox', name='Search music')
    expect(search).to_be_focused()
    search.fill('artist')
    page.get_by_role('button', name='Choose Artist 0', exact=True).click()
    page.get_by_role('button', name='Choose Artist 1', exact=True).click()
    page.get_by_role('button', name='Back to my picks', exact=True).click()
    page.get_by_role('button', name='Coming from Spotify?').click()
    expect(page.get_by_role('heading', name='Your old favorites can come too.')).to_be_visible()
    page.get_by_role('button', name='How to request my files').click()
    expect(page.get_by_text('Extended streaming history:', exact=False)).to_be_visible()
    page.get_by_role('button', name='Back to my picks').click()
    page.reload()
    expect(page.get_by_role('button', name='Remove Artist 0', exact=True)).to_be_visible()
    expect(page.get_by_role('button', name='Remove Artist 1', exact=True)).to_be_visible()
    page.get_by_role('button', name='Choose Artist 2', exact=True).click()
    find_first_set = page.get_by_role('button', name='Find my first set', exact=True)
    expect(find_first_set.locator('svg')).to_have_count(0)
    find_first_set.click()
    expect(page.get_by_role('button', name='Play my first set', exact=True)).to_be_visible()
    assert len(store.discovery.starter_artists()) == 3
    plays = store.history.play_events_since(0)
    assert len(plays) == (5 if catalog_state == 'incidental_live' else 0)
    assert page.locator('body').evaluate('(body) => body.scrollWidth <= innerWidth')
    assert page.locator('.artist-start h2:visible').evaluate('(el) => getComputedStyle(el).textAlign') == 'left'
    expect(page.locator('.festival-intro-sub')).to_have_text('Your first set is ready')
    page.screenshot(path=tmp_path / f'artist-picks-{catalog_state}-{width}.png', full_page=True)
    selected = page.get_by_role('button', name='Play my first set', exact=True).evaluate(
        '''button => JSON.parse(button.closest('section').querySelector('[data-tracks]').dataset.tracks)''')
    assert len(selected) == 12
    assert len({track['video_id'] for track in selected}) == 12
    expect(page.locator('#app-page')).to_have_css('opacity', '1')
    page.screenshot(path=artifacts / 'artist-first-set-ready.png', full_page=True)
    page.get_by_role('button', name='Play my first set', exact=True).click()
    expect(page.get_by_role('heading', name='Your music is on its way.')).to_be_visible()
    page.wait_for_function('''() => {
        const state = window.playbackController.state();
        return state?.entry.playlistId && !state.starting && state.paused === false;
    }''')
    playback = page.evaluate('window.playbackController.state()')
    saved = store.playlists.device_playlist(playback['entry']['playlistId'])
    assert [row['primary_video_id'] for row in saved['entries']] == [
        track['video_id'] for track in selected]
    assert [row['recording_id'] for row in saved['entries']] == [
        store.tracks.recording_for_source(track['video_id']) for track in selected]
    artist_flow_evidence['selected'] = selected
    artist_flow_evidence['saved_entries'] = saved['entries']
    artist_flow_evidence['playback'] = playback
    expect(page.locator('#app-page')).to_have_css('opacity', '1')
    page.screenshot(path=artifacts / 'artist-first-set-playing.png', full_page=True)
    assert page.url.rstrip('/') == artist_app
    page.reload()
    expect(page.get_by_role('heading', name='Your first set is waiting.')).to_be_visible()
    page.evaluate('window.artistDocument = document; window.artistMap = document.querySelector(".festival-map"); window.artistPlayer = document.querySelector(".global-now-playing")')
    page.get_by_role('button', name='Play my first set', exact=True).click()
    page.wait_for_function('''() => {
        const state = window.playbackController.state();
        return state?.entry.videoId === 'song00' && !state.starting && state.paused === false;
    }''')
    expect(page.get_by_role('heading', name='Your first set is waiting.')).to_be_visible()
    # A playback snapshot alone cannot graduate setup before durable live evidence.
    store.history.record_play_event(1, 'song 0-0|artist 0', 'song00', 1001,
                                    context_choice=True, publish_progress=True)
    page.evaluate('window.dispatchEvent(new CustomEvent("bridge-status", {detail:{connected:true}}))')
    expect(page.get_by_role('region', name='Festival roadmap', exact=True)).to_be_visible()
    first_set = page.locator('button.festival-first-set')
    expect(first_set).to_have_count(1)
    expect(first_set).to_have_accessible_name('Go to my first set')
    expect(first_set).to_be_visible()
    map_target = page.locator('.festival-destination[aria-label="Go to my first set"]')
    expect(map_target).to_have_count(1)
    expect(map_target).to_be_visible()
    expect(page.get_by_role('heading', name='Start with songs or artists you love.', exact=True)).to_have_count(0)
    expect(page.locator('#gen-onboard_library')).to_be_visible()
    expect(page.locator('#gen-onboard_library .starter-track')).to_have_count(12)
    assert page.evaluate('artistDocument === document && artistMap === document.querySelector(".festival-map") && artistPlayer === document.querySelector(".global-now-playing")')
    # The first artist set is useful output, not the four eligible prepared mixes
    # required to unlock the Mix tapes destination (#564).
    expect(page.get_by_role('tab', name='Mix tapes', exact=True)).to_have_count(0)
    growth = page.request.get(artist_app + '/home/growth')
    assert growth.status == 200
    artist_flow_evidence['growth_after_first_play'] = growth.json()
    assert not artist_flow_evidence['growth_after_first_play']['ready_formats']['mixes']
    # Saving the first set starts an optional achievement, but its distant
    # route must stay dark until it is explored. Only the connected core
    # preparation frontier receives the blue path light. A destination can
    # span several shared walking sections without lighting another branch.
    frontier = page.locator('.festival-routes .growth-route.is-preparing:visible')
    expect(page.locator('.festival-routes [data-destination="foundation"].is-preparing')).to_be_visible()
    assert frontier.evaluate_all('''routes => routes.length > 0 && routes.every(
        route => route.dataset.destinations.split(' ').includes('foundation'))''')
    expect(page.locator('.festival-routes [data-destination="milestones"]')).to_be_hidden()
    assert page.url.rstrip('/') == artist_app
    assert len(store.discovery.starter_artists()) == 3
    assert page.locator('body').evaluate('body => body.scrollWidth <= innerWidth')
    artist_flow_evidence['geometry_after_first_play'] = page.evaluate('''() => ({
        viewport: {width: innerWidth, height: innerHeight},
        bodyWidth: document.body.scrollWidth,
        map: document.querySelector('.festival-map-scroll').getBoundingClientRect().toJSON(),
        starter: document.querySelector('#gen-onboard_library').getBoundingClientRect().toJSON()
    })''')
    page.screenshot(path=tmp_path / f'artist-first-listen-durable-{width}.png', full_page=True)
    expect(page.locator('#app-page')).to_have_css('opacity', '1')
    page.screenshot(path=artifacts / 'artist-first-listen-durable.png', full_page=True)
    assert not errors
    artist_flow_evidence['status'] = 'passed'


def test_artist_start_playback_clear_backoff_and_swap_retry(artist_app, store, page):
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    _save_artists(page, artist_app, 3)

    state_requests = []
    start_attempts = {'count': 0}

    def intercept_state(route):
        state_requests.append(time.monotonic())
        route.continue_()

    def intercept_start(route):
        start_attempts['count'] += 1
        if start_attempts['count'] == 1:
            # First graduation swap fails transiently; subsequent retry must graduate.
            route.fulfill(status=500, body='transient')
            return
        route.continue_()

    page.goto(artist_app)
    expect(page.locator('#onboarding-start[data-onboarding-artists]')).to_be_visible()

    # 1. Cleared playback state ({error: undefined}) must not throw TypeError.
    page.evaluate('''() => {
        const el = document.querySelector('#onboarding-start');
        const data = Alpine.$data(el);
        data.pendingPlaylist = 42;
        window.dispatchEvent(new CustomEvent('playback-state', {detail: {error: undefined}}));
    }''')
    assert not errors

    # 2. Rapid playback-local-progress events while pending must respect backoff (no polling storm).
    page.route('**/home/onboard/artists/state', intercept_state)
    page.evaluate('''() => {
        window.playbackController = {
            state: () => ({entry: {playlistId: 42}, paused: false, starting: false, failed: false}),
        };
        const el = document.querySelector('#onboarding-start');
        Alpine.$data(el).pendingPlaylist = 42;
        sessionStorage.setItem('tc-artist-first-playlist', JSON.stringify({id: 42, expires: Date.now() + 600000}));
        window.dispatchEvent(new CustomEvent('playback-state', {
            detail: {entry: {playlistId: 42}, paused: false, starting: false, failed: false},
        }));
    }''')
    # Wait for first check to finish and arm backoff timer, then spam 12 local progress ticks.
    page.wait_for_function('() => Alpine.$data(document.querySelector("#onboarding-start")).playbackRetry !== null')
    before_spam = len(state_requests)
    page.evaluate('''() => {
        for (let i = 0; i < 12; i++) {
            window.dispatchEvent(new CustomEvent('playback-local-progress'));
        }
    }''')
    page.wait_for_timeout(120)
    assert len(state_requests) == before_spam, f'Expected backoff to hold, got {len(state_requests) - before_spam} extra requests'

    # 3. Transient failure of /home/onboard/start swap and overlapping/failed /home/growth
    # reads must still graduate and light the preparing route to Foundation (#2552).
    held_growth = []
    growth_attempts = {'count': 0}

    def intercept_growth(route):
        growth_attempts['count'] += 1
        if growth_attempts['count'] == 1:
            # Older in-flight pre-graduation refresh held across graduation.
            held_growth.append((route, route.fetch()))
            return
        if growth_attempts['count'] == 2:
            # First follow-up refresh hits a transient 503 under load.
            route.fulfill(status=503, body='busy')
            return
        route.continue_()

    page.route('**/home/growth*', intercept_growth)
    with page.expect_request('**/home/growth*'):
        page.evaluate('void Alpine.$data(document.querySelector(".home-growth")).refresh(true)')
    page.wait_for_function('() => Alpine.$data(document.querySelector(".home-growth")).refreshing === true')

    page.route('**/home/onboard/start', intercept_start)
    store.history.record_play_event(1, 'song 0-0|artist 0', 'song00', 1001,
                                    context_choice=True, publish_progress=True)
    page.evaluate('window.dispatchEvent(new CustomEvent("setup-progress"))')
    page.wait_for_function('() => document.querySelector("#onboarding-start[data-onboarding-artists]") === null', timeout=5000)
    assert start_attempts['count'] >= 2
    assert page.evaluate('sessionStorage.getItem("tc-artist-first-playlist")') is None
    # Release the stale pre-graduation /home/growth response AFTER artist-started fired while refreshing=true.
    stale_route, stale_response = held_growth.pop(0)
    stale_route.fulfill(response=stale_response)
    expect(page.locator('.festival-routes [data-destination="foundation"].is-preparing')).to_be_visible()
    assert growth_attempts['count'] >= 3
    assert not errors
