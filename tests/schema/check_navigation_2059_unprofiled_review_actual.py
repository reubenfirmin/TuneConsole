"""Observe ordinary navigation without CPU profiling or patched rendering methods."""
from contextlib import closing
import json
import socket
from urllib.parse import urlsplit

from playwright.sync_api import expect
import pytest
import uvicorn

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.providers import genres
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_ordinary_library_navigation_without_profiling(page, monkeypatch):
    evidence = {'scope': 'Private actual library, controlled providers, no audio; no CPU profiler',
                'steps': [], 'requests': [], 'errors': []}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed private actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    monkeypatch.setattr(genres, 'configure', lambda *args, **kwargs: None)
    page.set_viewport_size({'width': 1600, 'height': 1000})
    page.on('pageerror', lambda error: evidence['errors'].append(str(error)))
    page.add_init_script("""window.reviewNavigation = [];
        navigation.addEventListener('navigate', event => {
            const step = {url:event.destination.url, start:performance.now()};
            navigation.addEventListener('navigatesuccess', () => {
                requestAnimationFrame(() => requestAnimationFrame(() => {
                    window.reviewNavigation.push({...step,
                        seconds:(performance.now() - step.start) / 1000});
                }));
            }, {once:true});
        });""")

    def completed(request):
        if request.resource_type in ('document', 'fetch', 'xhr'):
            response = request.response()
            evidence['requests'].append({'method': request.method, 'path': urlsplit(request.url).path,
                'status': response.status if response else None, 'timing': request.timing})

    page.on('requestfinished', completed)
    output = report_file('unprofiled-navigation-review.json')
    with closing((store := Store(path)).conn):
        store.init_schema()
        clients = {account.id: FakeClient() for account in store.accounts.get_accounts()}
        app = create_app(store, lambda: clients, background_work=False)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            base = f'http://127.0.0.1:{listener.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='warning'))
            with LiveServer(server, sockets=[listener]):
                page.goto(base + '/playlists')
                expect(page.locator('main h1')).to_have_text('Playlists')
                for index, label in enumerate(('Albums', 'Artists', 'Playlists')):
                    before = page.evaluate('performance.now()')
                    page.locator(f'.topbar nav a[href="/{label.lower()}"]').click()
                    page.wait_for_function('''({path, before}) => window.reviewNavigation.some(
                        step => step.start >= before && new URL(step.url).pathname === path)''',
                        arg={'path': '/' + label.lower(), 'before': before})
                    expect(page.locator('main h1')).to_have_text(label)
                    expect(page.locator('#app-page')).not_to_have_attribute('aria-busy', 'true')
                    step = page.evaluate('''({path, before}) => window.reviewNavigation.find(
                        step => step.start >= before && new URL(step.url).pathname === path)''',
                        {'path': '/' + label.lower(), 'before': before})
                    evidence['steps'].append({'label': label, **step})
                    page.screenshot(path=report_file(f'unprofiled-{index}-{label.lower()}.png'))
                    output.write_text(json.dumps(evidence, indent=2))
                evidence['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                assert not evidence['errors']
        output.write_text(json.dumps(evidence, indent=2))
