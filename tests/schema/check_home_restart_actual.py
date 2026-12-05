"""Home navigation across a real backend restart on a private library snapshot."""
from contextlib import closing
import json
import time
from urllib.parse import urlsplit

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.browser_fixtures import _free_port
from tests.home_restart_support import home_asset_builds, start_local_audio, assert_local_audio_continues
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
@pytest.mark.parametrize('interrupted', ['script', 'fragment'])
@pytest.mark.parametrize('build', ['same', 'changed'])
def test_actual_home_survives_backend_restart(page, monkeypatch, interrupted, build, home_asset_builds):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    started = time.monotonic()
    label = f'{build}-{interrupted}'
    report = {'interrupted': interrupted, 'build': build, 'responses': [], 'failures': [], 'console': [],
              'errors': [], 'phases': []}
    page.on('response', lambda response: report['responses'].append({
        'seconds': round(time.monotonic() - started, 3), 'url': response.url,
        'status': response.status, 'resource': response.request.resource_type,
        'timing': response.request.timing}))
    page.on('requestfailed', lambda request: report['failures'].append({
        'seconds': round(time.monotonic() - started, 3), 'url': request.url,
        'error': request.failure}))
    page.on('pageerror', lambda error: report['errors'].append(str(error)))
    page.on('console', lambda message: report['console'].append({
        'seconds': round(time.monotonic() - started, 3),
        'type': message.type, 'text': message.text}))
    page.route('https://**', lambda route: route.abort())
    page.set_viewport_size({'width': 1440, 'height': 1000})
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        port = _free_port()
        origin = f'http://127.0.0.1:{port}'

        def start():
            app = create_app(store, lambda: {}, background_work=False)
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port,
                                                   log_level='warning'))
            return LiveServer(server)

        running = start()
        try:
            page.goto(origin + '/?panel=directions#directions')
            expect(page.locator('[data-dash="directions"] .gen-card')).not_to_have_count(0)
            page.get_by_role('tab', name='Mix tapes').click()
            start_local_audio(page)
            expect(page.locator('.global-now-playing .hs-now-title')).to_have_text('Current song')
            report['old_asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
            expect(page.locator('html')).to_have_css('--home-asset-build', 'old')
            if interrupted == 'fragment':
                page.evaluate('''async () => {
                  const assets = JSON.parse(document.getElementById('home-area-assets').textContent);
                  await loadHomeScripts(assets.scripts.radio, assets.version, () => true);
                }''')
            running.close()
            running = None
            report['phases'].append({'phase': 'backend stopped', 'seconds': time.monotonic() - started})
            page.get_by_role('tab', name='On air').click()
            page.wait_for_timeout(2200)
            expected_failure = '/static/' if interrupted == 'script' else 'fragment=1'
            assert any(expected_failure in failure['url'] for failure in report['failures'])
            expect(page.locator('[data-dash="directions"] .gen-card').first).to_be_visible()
            expect(page.get_by_role('tab', name='Mix tapes')).to_have_attribute('aria-selected', 'true')
            expect(page.locator('[data-dash="radio"]')).to_be_hidden()
            expect(page.locator('.global-now-playing .hs-now-title')).to_have_text('Current song')
            assert_local_audio_continues(page)
            page.screenshot(path=report_file(f'home-restart-{label}-while-offline.png'), full_page=True)
            if build == 'changed':
                home_asset_builds('new')
            running = start()
            restarted = time.monotonic()
            report['phases'].append({'phase': 'backend ready again', 'seconds': restarted - started})
            expect(page.locator('[data-dash="radio"] .radio-home')).to_be_visible(timeout=15000)
            page.wait_for_function('''() => {
              const element = document.querySelector('.radio-home');
              return element && typeof Alpine.$data(element).start === 'function';
            }''')
            report['phases'].append({'phase': 'On Air mounted',
                                     'seconds': time.monotonic() - started,
                                     'after_restart_seconds': time.monotonic() - restarted})
            assert_local_audio_continues(page)
            report['new_asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
            if build == 'changed':
                assert report['new_asset_version'] != report['old_asset_version']
                expect(page.locator('html')).to_have_css('--home-asset-build', 'new')
                assert page.evaluate('window.homeBuildLoaded') == 'new'
                assert page.evaluate('window.radioBuildOpened') == 'new'
                assert "window.radioBuildLoaded = 'new'" in page.request.get(
                    origin + '/static/radio.js?v=' + report['new_asset_version']).text()
            else:
                assert report['new_asset_version'] == report['old_asset_version']
            expect(page.locator('.global-now-playing').get_by_role('button', name='Pause', exact=True)).to_be_visible()
            page.screenshot(path=report_file(f'home-restart-{label}-on-air.png'), full_page=True)
            for label, area, content in (
                ('Long play', 'album-choices', '#home-album-choices'),
                ('Mix tapes', 'directions', '.gen-card'),
                ('On air', 'radio', '.radio-home'),
            ):
                visit = time.monotonic()
                page.get_by_role('tab', name=label).click()
                expect(page.locator(f'[data-dash="{area}"] {content}').first).to_be_visible(timeout=15000)
                report['phases'].append({'phase': label, 'seconds': time.monotonic() - visit})
            assert_local_audio_continues(page)
            report['audio_before_explicit_navigation'] = page.evaluate('''() => ({
              seconds: originalAudio.currentTime, paused: originalAudio.paused,
              interruptions: audioInterruptions})''')
            # A fresh document after restart must mount the same tab normally.
            visit = time.monotonic()
            response = page.goto(origin + '/?panel=radio#radio')
            assert response is not None and response.ok
            expect(page.locator('.radio-home')).to_be_visible()
            page.wait_for_function("typeof Alpine.$data(document.querySelector('.radio-home')).start === 'function'")
            report['phases'].append({'phase': 'fresh On Air document', 'seconds': time.monotonic() - visit})
            assert not report['errors']
            assert not any(urlsplit(response['url']).path.startswith(('/play', '/radio/start'))
                           for response in report['responses'])
        finally:
            if running is not None:
                running.close()
            report_file(f'home-restart-{build}-{interrupted}.json').write_text(json.dumps(report, indent=2))
