"""A failed Home tab load must recover without another click or page reload."""
import json
from pathlib import Path
import time
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect
from tests.browser.playback_socket import mock_playback

from tests.home_fixture_support import browser_store as store, returning_listener
from tests.home_restart_support import home_asset_builds, start_local_audio, assert_local_audio_continues
from tests.onboarding_support import publish_live_mix_inputs, publish_personal_album


def test_browser_app_reopens_replaced_static_assets(store, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from yt_playlist.web import app as webapp

    # Exercise the package path used by the browser fixtures without changing
    # files in the checkout or interfering with another browser worker.
    home = Path(webapp.__file__).parent / 'static' / 'home.js'
    source = tmp_path / 'home.js'
    original_open = Path.open

    def open_asset(path, *args, **kwargs):
        return original_open(source if path == home else path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', open_asset)
    for version in ('first', 'second'):
        replacement = tmp_path / 'next.js'
        replacement.write_text(f'window.browserAsset = "{version}";')
        replacement.replace(source)
        app = webapp.create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            script = client.get('/static/home.js')
            bundle = client.get('/static/home-shell.js')
            assert script.content == source.read_bytes()
            assert script.content in bundle.content


@pytest.fixture
def home_with_tabs(store, monkeypatch, home_pages_only, request):
    from yt_playlist.rec import account_growth

    publish_live_mix_inputs(store)
    publish_personal_album(store, count=2)
    returning_listener(store, 'mixes', 'radio', 'albums', now=1000)
    store.settings.set_setting('home_format', 'albums')
    store.settings.set_setting('last_sync_at', '1000')
    store.onboarding_progress.record(1000, usable=('discover',))
    return request.getfixturevalue('live_app')


def test_home_tab_recovers_after_three_script_failures(home_with_tabs, page, request):
    errors, network, attempts = [], [], []
    started = time.monotonic()
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('response', lambda response: network.append({
        'seconds': round(time.monotonic() - started, 3),
        'url': response.url, 'status': response.status}))
    page.on('requestfailed', lambda failed: network.append({
        'seconds': round(time.monotonic() - started, 3),
        'url': failed.url, 'failure': failed.failure}))
    page.route('https://**', lambda route: route.abort())
    mock_playback(page, {
        'connected': True, 'now_playing': {'video_id': 'still-playing',
        'title': 'Current song', 'artist': 'Current artist', 'paused': False}})

    def unavailable_script(route):
        attempts.append(time.monotonic() - started)
        if len(attempts) <= 3:
            route.abort('connectionrefused')
        else:
            route.continue_()

    page.route('**/static/radio.js?*', unavailable_script)
    page.goto(home_with_tabs + '/')
    expect(page.get_by_role('heading', name='Your next record')).to_be_visible()
    card = page.locator('.global-now-playing')
    expect(card.locator('.hs-now-title')).to_have_text('Current song')
    page.evaluate('window.originalDocument = document; window.originalPlayer = document.querySelector(".global-now-playing")')
    try:
        with page.expect_request(lambda request: '/static/radio.js?' in request.url and len(attempts) >= 2):
            page.get_by_role('tab', name='On air').click()
        # While the destination is unavailable, keep the current content and
        # selected tab together. Eventual recovery alone would miss the blank.
        expect(page.get_by_role('heading', name='Your next record')).to_be_visible()
        expect(page.get_by_role('tab', name='Long play')).to_have_attribute('aria-selected', 'true')
        expect(page.locator('[data-dash="radio"]')).to_be_hidden()
        page.screenshot(path=Path(request.config.getoption('output')) / 'home-tab-interrupted.png', full_page=True)
        expect(page.locator('[data-dash="radio"] .radio-home')).to_be_visible(timeout=12000)
        expect(page.get_by_role('tab', name='On air')).to_have_attribute('aria-selected', 'true')
        assert len(attempts) == 4
        assert page.evaluate('document === window.originalDocument && window.originalPlayer === document.querySelector(".global-now-playing")')
        expect(card.locator('.hs-now-title')).to_have_text('Current song')
        expect(card.get_by_role('button', name='Pause', exact=True)).to_be_visible()
        page.get_by_role('tab', name='Mix tapes').click()
        expect(page.locator('[data-dash="directions"] .gen-card')).not_to_have_count(0)
        page.get_by_role('tab', name='Long play').click()
        expect(page.get_by_role('heading', name='Your next record')).to_be_visible()
        page.get_by_role('tab', name='On air').click()
        expect(page.locator('[data-dash="radio"] .radio-home')).to_be_visible()
        assert not errors
    finally:
        output = Path(request.config.getoption('output'))
        output.mkdir(parents=True, exist_ok=True)
        (output / 'home-tab-recovery.json').write_text(json.dumps({
            'script_attempts': attempts, 'requests': network, 'errors': errors}, indent=2))
        page.screenshot(path=output / 'home-tab-recovery.png', full_page=True)


def test_leaving_home_tab_cancels_asset_recovery(home_with_tabs, page):
    attempts = []
    page.route('https://**', lambda route: route.abort())

    def unavailable_script(route):
        attempts.append(route.request.url)
        route.abort('connectionrefused')

    page.route('**/static/radio.js?*', unavailable_script)
    page.goto(home_with_tabs + '/')
    expect(page.get_by_role('heading', name='Your next record')).to_be_visible()
    page.get_by_role('tab', name='On air').click()
    with page.expect_request('**/static/radio.js?*'):
        pass
    page.get_by_role('tab', name='Long play').click()
    expect(page.get_by_role('heading', name='Your next record')).to_be_visible()
    count = len(attempts)
    # Longer than both the first retry delay and the capped retry interval.
    page.wait_for_timeout(2200)
    assert len(attempts) == count


@pytest.fixture
def updating_home(home_asset_builds, request):
    return request.getfixturevalue('home_with_tabs')


@pytest.mark.parametrize('entry', ['reload', 'navigation', 'unopened_tab', 'cached_tab'])
def test_changed_stylesheet_is_adopted_on_normal_navigation(updating_home, page, entry):
    from yt_playlist.web import app as webapp

    stylesheet = Path(webapp.__file__).parent / 'static' / 'app-styles.css'
    original = stylesheet.read_text()
    stylesheet.write_text(original + '\n#app-page { outline: 2px solid rgb(12, 34, 56); }\n')
    # Do not route requests here: Playwright routing disables the HTTP cache
    # and would hide the stale-cache behavior this check is meant to exercise.
    page.goto(updating_home + '/', wait_until='domcontentloaded')
    expect(page.get_by_role('heading', name='Your next record')).to_be_visible()
    expect(page.locator('#app-page')).to_have_css('outline-color', 'rgb(12, 34, 56)')
    old = page.locator('link[rel="stylesheet"]').get_attribute('href')
    page.evaluate('window.cssDocument = document; window.cssPlayer = document.querySelector(".global-now-playing")')
    if entry == 'cached_tab':
        page.get_by_role('tab', name='Mix tapes').click()
        expect(page.locator('[data-dash="directions"] .gen-card').first).to_be_visible()
        page.get_by_role('tab', name='Long play').click()
        expect(page.get_by_role('heading', name='Your next record')).to_be_visible()
    stylesheet.write_text(original + '\n#app-page { outline: 2px solid rgb(65, 43, 21); }\n')
    if entry == 'reload':
        page.reload(wait_until='domcontentloaded')
    elif entry == 'navigation':
        page.locator('.topbar a[href="/playlists"]').click()
        expect(page.locator('.topbar a[href="/playlists"]')).to_have_class('active')
        page.get_by_role('link', name='Home', exact=True).click()
    else:
        page.get_by_role('tab', name='Mix tapes' if entry == 'cached_tab' else 'On air').click()
    expect(page.locator('#app-page')).to_have_css('outline-color', 'rgb(65, 43, 21)')
    assert page.locator('link[rel="stylesheet"]').get_attribute('href') != old
    expect(page.locator('link[rel="stylesheet"]')).to_have_count(1)
    if entry != 'reload':
        assert page.evaluate('document === cssDocument && document.querySelector(".global-now-playing") === cssPlayer')


@pytest.mark.parametrize('entry', ['fragment', 'navigation'])
def test_home_build_change_preserves_local_playback(updating_home, home_asset_builds, page, request, entry):
    errors, responses, console = [], [], []
    started = time.monotonic()
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('console', lambda message: console.append({'type': message.type, 'text': message.text}))
    page.on('response', lambda response: responses.append({
        'seconds': round(time.monotonic() - started, 3), 'url': response.url,
        'status': response.status, 'timing': response.request.timing}))
    page.route('https://**', lambda route: route.abort())
    page.goto(updating_home + '/')
    expect(page.get_by_role('heading', name='Your next record')).to_be_visible()
    old = page.locator('meta[name="app-asset-version"]').get_attribute('content')
    # Load the old area code, including its global state, before the update.
    # On Air remains unopened, so its first fragment can discover the new build.
    page.evaluate('''async () => {
      const assets = JSON.parse(document.getElementById('home-area-assets').textContent);
      for (const area of Object.values(assets.scripts))
        await loadHomeScripts(area, assets.version, () => true);
    }''')
    assert page.evaluate('window.homeBuildLoaded') == 'old'
    assert page.evaluate('window.radioBuildLoaded') == 'old'
    page.get_by_role('tab', name='Mix tapes').click()
    expect(page.locator('[data-dash="directions"] .gen-card').first).to_be_visible()
    page.get_by_role('tab', name='Long play').click()
    expect(page.get_by_role('heading', name='Your next record')).to_be_visible()
    start_local_audio(page)
    if entry == 'navigation':
        page.locator('.topbar a[href="/playlists"]').click()
        expect(page.locator('.topbar a[href="/playlists"]')).to_have_class('active')
    home_asset_builds('new')
    changed_at = time.monotonic()
    try:
        if entry == 'fragment':
            page.get_by_role('tab', name='On air').click()
        else:
            page.get_by_role('link', name='Home', exact=True).click()
            expect(page.get_by_role('heading', name='Your next record')).to_be_visible(timeout=30000)
            page.get_by_role('tab', name='On air').click()
        expect(page.locator('[data-dash="radio"] .radio-home')).to_be_visible(timeout=30000)
        page.wait_for_function("window.radioBuildOpened === 'new'")
        recovered_ms = (time.monotonic() - changed_at) * 1000
        new = page.locator('meta[name="app-asset-version"]').get_attribute('content')
        assert new and new != old
        assert page.evaluate('window.homeBuildLoaded') == 'new'
        assert page.evaluate('window.homeBuildLoads') == 2
        assert page.evaluate('window.radioBuildLoads') == 2
        assert "window.radioBuildLoaded = 'new'" in page.request.get(
            updating_home + '/static/radio.js?v=' + new).text()
        assert_local_audio_continues(page)
        expect(page.locator('.global-now-playing .hs-now-title')).to_have_text('Current song')
        # The new token remains in force; subsequent navigation must not reload
        # the document or register each Home script's listeners again.
        for label, area, content in (
            ('Mix tapes', 'directions', '.gen-card'),
            ('Long play', 'album-choices', '#home-album-choices'),
            ('On air', 'radio', '.radio-home'),
        ):
            page.get_by_role('tab', name=label).click()
            expect(page.locator(f'[data-dash="{area}"] {content}').first).to_be_visible()
        page.locator('.topbar a[href="/playlists"]').click()
        expect(page.locator('.topbar a[href="/playlists"]')).to_have_class('active')
        page.get_by_role('link', name='Home', exact=True).click()
        expect(page.get_by_role('tab', name='On air')).to_be_visible()
        page.get_by_role('tab', name='On air').click()
        expect(page.locator('.radio-home')).to_be_visible()
        assert page.evaluate('window.homeBuildLoads') == 2
        assert page.evaluate('window.radioBuildLoads') == 2
        assert_local_audio_continues(page)
        assert not errors
    finally:
        output = Path(request.config.getoption('output'))
        output.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=output / f'home-{entry}-after-build-change.png', full_page=True)
        (output / f'home-{entry}-build-change.json').write_text(json.dumps({
            'old_version': old,
            'new_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
            'recovered_ms': locals().get('recovered_ms'),
            'audio': page.evaluate('''() => ({paused: originalAudio?.paused,
              time: originalAudio?.currentTime, interruptions: window.audioInterruptions})'''),
            'requests': responses, 'errors': errors, 'console': console}, indent=2))


def test_installed_home_preserves_content_during_asset_interruption(page, request):
    """Opt-in browser acceptance; never restart or control the installed player."""
    origin = request.config.getoption('base_url')
    if not origin:
        pytest.skip('Use --base-url for explicit installed-app acceptance')
    assert urlsplit(origin).hostname in ('localhost', '127.0.0.1', '::1')
    origin = origin.rstrip('/')
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    report = {'requests': [], 'errors': [], 'console': [], 'blocked_writes': [], 'phases': []}
    started = time.monotonic()
    page.on('pageerror', lambda error: report['errors'].append(str(error)))
    page.on('console', lambda message: report['console'].append({'type': message.type, 'text': message.text}))
    page.on('response', lambda response: report['requests'].append({
        'url': response.url, 'status': response.status, 'timing': response.request.timing,
        'seconds': time.monotonic() - started}))

    def read_only(route):
        if route.request.method not in ('GET', 'HEAD'):
            report['blocked_writes'].append(route.request.url)
            route.fulfill(json={})
        else:
            route.continue_()

    page.route('**/*', read_only)
    # Hold the browser's player socket locally instead of registering another
    # playback device or letting a player controller send commands upstream.
    page.route_web_socket('**/player/ws*', lambda socket: None)
    attempts = []

    def unavailable_script(route):
        attempts.append(time.monotonic() - started)
        if len(attempts) <= 3:
            route.abort('connectionrefused')
        else:
            route.continue_()

    page.route('**/static/radio.js?*', unavailable_script)
    page.set_viewport_size({'width': 1440, 'height': 1000})
    try:
        response = page.goto(origin + '/?panel=directions#directions', wait_until='domcontentloaded')
        assert response.ok
        assert 'openingPanel' in response.text(), 'Installed app has not loaded the updated Home template'
        expect(page.locator('[data-dash="directions"] .gen-card').first).to_be_visible(timeout=30000)
        page.evaluate('window.originalDocument = document; window.originalPlayer = document.querySelector(".global-now-playing")')
        with page.expect_request(lambda item: '/static/radio.js?' in item.url and len(attempts) >= 2):
            page.get_by_role('tab', name='On air').click()
        expect(page.locator('[data-dash="directions"] .gen-card').first).to_be_visible()
        expect(page.get_by_role('tab', name='Mix tapes')).to_have_attribute('aria-selected', 'true')
        page.screenshot(path=output / 'installed-home-interrupted.png', full_page=True)
        expect(page.locator('[data-dash="radio"] .radio-home')).to_be_visible(timeout=30000)
        expect(page.get_by_role('tab', name='On air')).to_have_attribute('aria-selected', 'true')
        report['phases'].append({'phase': 'On Air after three asset failures', 'seconds': time.monotonic() - started})
        page.screenshot(path=output / 'installed-home-recovered.png', full_page=True)
        for label, area, content in (
            ('Long play', 'album-choices', '#home-album-choices'),
            ('Mix tapes', 'directions', '.gen-card'),
            ('On air', 'radio', '.radio-home'),
        ):
            visit = time.monotonic()
            page.get_by_role('tab', name=label).click()
            expect(page.locator(f'[data-dash="{area}"] {content}').first).to_be_visible(timeout=30000)
            report['phases'].append({'phase': label, 'seconds': time.monotonic() - visit})
        assert page.evaluate('document === window.originalDocument && window.originalPlayer === document.querySelector(".global-now-playing")')
        assert not report['errors']
    finally:
        report['script_attempts'] = attempts
        (output / 'installed-home-recovery.json').write_text(json.dumps(report, indent=2))
