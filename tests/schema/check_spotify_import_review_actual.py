"""Inspect the reported Spotify Home action on a managed actual-library snapshot."""
from contextlib import closing
import json
import socket

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_migrated_import_reaches_retained_selection_from_home(page, monkeypatch):
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        before = store.settings.spotify_import_job()
        assert before['status'] == 'interrupted'
        assert 'prepared' not in before and 'preview_token' not in before
        assert len(before['source']['playlists']) == 69
        evidence['migrated_job'] = {'status': before['status'],
                                  'playlists': len(before['source']['playlists'])}
        app = create_app(store, dict, background_work=False)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('https://**', lambda route: route.abort())
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                base = f'http://127.0.0.1:{port}'
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(base + '/playlists')
                page.get_by_role('navigation', name='Main navigation').get_by_role(
                    'link', name='Home', exact=True).click()
                page.get_by_role('tab', name='Needs attention', exact=True).click()
                notice = page.locator('#spotify-library-notice')
                action = notice.get_by_role('link', name='Retry import', exact=True)
                expect(notice).to_be_visible()
                expect(action).to_be_visible()
                page.evaluate('document.fonts.ready')
                page.screenshot(path=report_file('spotify-original-home-1440.png'), full_page=True,
                                animations='disabled')
                evidence['entry'] = {'from': '/playlists', 'navigation': 'Home > Needs attention',
                                     'action': action.get_attribute('href')}
                action.click()
                expect(page).to_have_url(base + '/setup?tab=import&source=spotify-library')
                heading = page.get_by_role('heading', name='Choose what to import', exact=True)
                expect(heading).to_be_visible()
                start = page.get_by_role('button', name='Import selected music', exact=True)
                expect(start).to_be_visible()
                expect(page.locator('input[name="playlist_index"]')).to_have_count(69)
                expect(page.get_by_label('Import 252 saved albums')).to_be_checked()
                for width in (1440, 1920):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    start.scroll_into_view_if_needed()
                    page.wait_for_function("""() => document.getAnimations().filter(a =>
                        a.effect?.getTiming().iterations !== Infinity).every(a => a.playState !== 'running')""")
                    page.screenshot(path=report_file(f'spotify-retained-selection-{width}.png'),
                                    full_page=True, animations='disabled')
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                evidence['destination'] = {'url': page.url.removeprefix(base),
                                           'heading': heading.inner_text(), 'action': start.inner_text()}
                assert store.settings.spotify_import_job() == before
                assert not errors
                evidence['job_unchanged'] = True
                evidence['page_errors'] = errors
                # Inspect the dependency through the existing Tools/Audit path.
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(base + '/playlists')
                tools = page.get_by_role('button', name='Tools', exact=True)
                tools.click()
                audit = page.locator('.tools-pop').get_by_role('link', name='Audit', exact=True)
                expect(audit).to_be_visible()
                expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
                audit.click()
                page.locator('.audit-tabs').get_by_role('link', name='Model map', exact=True).click()
                page.get_by_role('combobox', name='Find a model or feature').fill('Curated collections')
                page.locator('#mm-results').get_by_role('button', name='Curated collections', exact=False).click()
                detail = page.get_by_role('dialog', name='Curated collections', exact=True)
                expect(detail).to_be_visible()
                expect(detail).to_contain_text('Spotify')
                evidence['model_detail'] = detail.inner_text()
                page.screenshot(path=report_file('spotify-curated-collections-map.png'),
                                full_page=True, animations='disabled')
    report_file('spotify-original-home.json').write_text(json.dumps(evidence, indent=2) + '\n')
