"""Explicit installed Local navigation observation; never sends mutations."""
from datetime import datetime, timezone
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect


@pytest.mark.browser
def test_installed_local_entry_read_only(page, request):
    output = Path(request.config.getoption('output'))
    report = {'observed_utc': datetime.now(timezone.utc).isoformat(),
              'entry_point': 'Installed Playlists > visible Local sidebar link',
              'requests': [], 'started_requests': [], 'failed_requests': [],
              'console': [], 'blocked': [], 'errors': [], 'native_actions': []}

    def readonly(route):
        if route.request.method in ('GET', 'HEAD'):
            route.continue_()
        else:
            report['blocked'].append({'method': route.request.method, 'url': route.request.url})
            route.abort()

    def completed(request):
        if request.resource_type in ('document', 'fetch', 'xhr'):
            response = request.response()
            report['requests'].append({'method': request.method, 'path': urlsplit(request.url).path,
                'status': response.status if response else None, 'timing': request.timing})

    page.route('**/*', readonly)
    page.on('request', lambda request: report['started_requests'].append(
        {'method': request.method, 'path': urlsplit(request.url).path})
        if request.resource_type in ('document', 'fetch', 'xhr') else None)
    page.on('requestfinished', completed)
    page.on('requestfailed', lambda request: report['failed_requests'].append(
        {'method': request.method, 'path': urlsplit(request.url).path, 'failure': request.failure}))
    page.on('console', lambda message: report['console'].append(message.text)
        if '[Navigation]' in message.text or message.type in ('error', 'warning') else None)
    page.on('pageerror', lambda error: report['errors'].append(str(error)))
    page.add_init_script("""window.reviewNavigation = [];
        navigation.addEventListener('navigate', event => {
            window.reviewStarted = {url:event.destination.url, started:performance.now()};
        });
        navigation.addEventListener('navigatesuccess', () => {
            const step = window.reviewStarted;
            if (step) requestAnimationFrame(() => requestAnimationFrame(() => {
                window.reviewNavigation.push({...step, painted:performance.now(),
                    seconds:(performance.now() - step.started) / 1000});
            }));
        });""")
    page.set_viewport_size({'width': 1600, 'height': 1000})
    try:
        page.goto('http://127.0.0.1:8765/playlists', timeout=45000)
        local = page.locator('#local-library-link')
        expect(local).to_be_visible()
        page.screenshot(path=str(output / 'installed-local-entry-menu.png'))
        local.click(timeout=45000)
        page.wait_for_function("window.reviewNavigation.some(step => new URL(step.url).pathname === '/library/local')",
                               timeout=45000)
        expect(page.locator('.local-track-table tbody tr').first).to_be_visible(timeout=45000)
        expect(page.locator('#app-page')).not_to_have_attribute('aria-busy', 'true')
        expect(page.locator('main')).to_have_css('opacity', '1')
        page.evaluate('document.fonts.ready')
        page.screenshot(path=str(output / 'installed-local-page-top-1600.png'))
        page.screenshot(path=str(output / 'installed-local-page-full-1600.png'), full_page=True)
        report.update(asset_version=page.locator('meta[name="app-asset-version"]').get_attribute('content'),
            chromium=page.context.browser.version, rows=page.locator('.local-track-table tbody tr').count(),
            navigation=page.evaluate('window.reviewNavigation'),
            headings=page.locator('main h1,main h2').all_text_contents(),
            page_text=page.get_by_role('navigation', name='Local track pages').inner_text(),
            usable=True)
        assert not report['errors']
    except Exception as error:
        report.update(usable=False, failure=str(error))
        raise
    finally:
        report.update(final_url=page.url,
            final_headings=page.locator('main h1,main h2').all_text_contents(),
            final_rows=page.locator('.local-track-table tbody tr').count(),
            final_asset_version=page.locator('meta[name="app-asset-version"]').get_attribute('content'),
            navigation=page.evaluate('window.reviewNavigation'),
            last_navigation_start=page.evaluate('window.reviewStarted'))
        page.screenshot(path=str(output / 'installed-local-final-top-1600.png'))
        (output / 'installed-local-navigation.json').write_text(json.dumps(report, indent=2) + '\n')
