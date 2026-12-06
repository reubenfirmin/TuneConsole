"""Explicit read-only review of ordinary installed navigation; never plays music."""
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect


@pytest.mark.browser
def test_click_ordinary_installed_library_pages(page, request, record_property):
    base = 'http://127.0.0.1:8765'
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    report = {'scope': 'Installed ordinary read navigation only; no playback or library mutation controls',
              'steps': [], 'requests': [], 'errors': [], 'console': [], 'failed_requests': []}

    def playback():
        response = page.request.get(base + '/bridge/status', timeout=30000)
        assert response.ok, response.status
        state = response.json()
        return {'connected': state.get('connected'), 'now_playing': {
            key: (state.get('now_playing') or {}).get(key)
            for key in ('title', 'artist', 'video_id', 'paused')}}

    def complete(request):
        if request.resource_type in ('document', 'fetch', 'xhr'):
            response = request.response()
            report['requests'].append({'method': request.method, 'path': urlsplit(request.url).path,
                'status': response.status if response else None, 'timing': request.timing})

    page.on('requestfinished', complete)
    page.on('requestfailed', lambda request: report['failed_requests'].append({
        'path': urlsplit(request.url).path, 'failure': request.failure}))
    page.on('console', lambda message: report['console'].append(message.text)
            if message.type in ('error', 'warning') or '[Navigation]' in message.text else None)
    page.on('pageerror', lambda error: report['errors'].append(str(error)))
    page.set_viewport_size({'width': 1600, 'height': 1000})
    page.set_default_timeout(30000)

    def ready():
        expect(page.locator('#app-page')).not_to_have_attribute('aria-busy', 'true', timeout=30000)
        expect(page.locator('main')).to_have_css('opacity', '1', timeout=30000)
        expect(page.locator('main h1, main [role="tablist"], main input[placeholder="Choose an artist, playlist, or song to start…"]').first).to_be_visible(timeout=30000)

    def visit(label, control, path):
        expect(control).to_be_visible()
        control.scroll_into_view_if_needed()
        step = {'action': label, 'from': page.url, 'control': control.inner_text()}
        previous_page = page.locator('#app-page').element_handle()
        started = time.monotonic()
        try:
            control.click()
            page.wait_for_url(path)
            previous_page.wait_for_element_state('hidden', timeout=30000)
            ready()
            step.update(seconds_to_usable=time.monotonic() - started,
                        url=page.url, heading=page.title(),
                        asset=page.locator('meta[name="app-asset-version"]').get_attribute('content'))
            step['usable'] = True
        except Exception as error:
            step.update(seconds_until_failure=time.monotonic() - started, error=str(error), url=page.url)
            step['usable'] = False
        finally:
            report['steps'].append(step)
            page.screenshot(path=str(output / f'navigation-{len(report["steps"]):02d}.png'))
            (output / 'observed.json').write_text(json.dumps(report, indent=2))
        return step['usable']

    def sidebar(name):
        return page.get_by_role('navigation', name='Main navigation').get_by_role('link', name=name, exact=True)

    try:
        report['playback_before'] = playback()
        start = time.monotonic()
        page.goto(base + '/playlists')
        ready()
        report['initial_playlists_seconds'] = time.monotonic() - start
        playlist = page.locator('a.ptitle:visible').filter(has_text=re.compile(r'^Part Three$')).first
        visit('Open Part Three playlist', playlist, re.compile(r'/playlist/\d+'))
        visit('Return to Playlists', sidebar('Playlists'), re.compile(r'/playlists(?:\?.*)?$'))
        playlist = page.locator('a.ptitle:visible').filter(has_text=re.compile(r'^Drum and Bass 2025$')).first
        visit('Open the 249-song Drum and Bass playlist', playlist, re.compile(r'/playlist/\d+'))
        visit('Open Albums', sidebar('Albums'), re.compile(r'/albums(?:\?.*)?$'))
        album = page.locator('main a.ptitle[href^="/album"]:visible').first
        visit('Open an album from the library', album, re.compile(r'/album\?.+'))
        visit('Return to Albums', sidebar('Albums'), re.compile(r'/albums(?:\?.*)?$'))
        visit('Open Saved in YouTube albums', page.get_by_role('link', name='Saved in YouTube', exact=True),
              re.compile(r'/albums\?view=saved$'))
        saved = page.locator('main a.ptitle[href^="/album"]:visible').first
        visit('Open a saved album', saved, re.compile(r'/album\?.+'))
        visit('Open Artists', sidebar('Artists'), re.compile(r'/artists(?:\?.*)?$'))
        artist = page.locator('main a.ptitle.alink:visible').first
        visit('Open an artist', artist, re.compile(r'/artist\?.+'))
        visit('Open Home', sidebar('Home'), re.compile(r'/$'))
        visit('Open Clusters', sidebar('Clusters'), re.compile(r'/clusters(?:\?.*)?$'))
        assert all(step['usable'] for step in report['steps']), 'See observed.json for each navigation outcome'
    finally:
        report['playback_after'] = playback()
        (output / 'observed.json').write_text(json.dumps(report, indent=2))
        record_property('observed', json.dumps(report))
