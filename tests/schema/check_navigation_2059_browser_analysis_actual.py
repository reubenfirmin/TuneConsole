"""Separate existing library-list HTTP cost from visible browser navigation."""

from contextlib import closing
import json
import socket
from time import perf_counter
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
def test_actual_list_navigation_browser_analysis(page, monkeypatch):
    evidence = {'scope': 'Private actual library; periodic workers disabled; no audio',
                'steps': [], 'requests': [], 'errors': [], 'console': []}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed private actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    monkeypatch.setattr(genres, 'configure', lambda *args, **kwargs: None)
    page.set_viewport_size({'width': 1600, 'height': 1000})
    page.set_default_timeout(30000)
    page.on('pageerror', lambda error: evidence['errors'].append(str(error)))
    page.on('console', lambda message: evidence['console'].append(message.text)
            if message.type in ('warning', 'error') or '[Navigation]' in message.text else None)
    page.add_init_script("""window.navigationLongTasks = [];
        window.navigationTimings = [];
        navigation.addEventListener('navigate', event => {
            window.navigationStarted = {url:event.destination.url, started:performance.now()};
        });
        navigation.addEventListener('navigatesuccess', () => {
            const step = window.navigationStarted;
            if (step) requestAnimationFrame(() => requestAnimationFrame(() => {
                window.navigationTimings.push({...step, painted:performance.now(),
                    seconds:(performance.now() - step.started) / 1000});
            }));
        });
        new PerformanceObserver(list => {
            for (const entry of list.getEntries()) {
                window.navigationLongTasks.push({start: entry.startTime, duration: entry.duration});
            }
        }).observe({type: 'longtask', buffered: true});""")

    def completed(request):
        if request.resource_type in ('document', 'fetch', 'xhr'):
            response = request.response()
            evidence['requests'].append({'method': request.method,
                'path': urlsplit(request.url).path, 'status': response.status if response else None,
                'timing': request.timing})

    page.on('requestfinished', completed)
    profiler = page.context.new_cdp_session(page)
    profiler.send('Profiler.enable')
    output = report_file('ordinary-navigation-browser-analysis.json')
    store = Store(path)
    with closing(store.conn):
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
                page.evaluate('''() => {
                    window.navigationAnalysisPhases = [];
                    const wrap = (object, key) => {
                        const original = object[key];
                        object[key] = function(...args) {
                            const start = performance.now();
                            try { return original.apply(this, args); }
                            finally { window.navigationAnalysisPhases.push({
                                name: key, start, duration: performance.now() - start}); }
                        };
                    };
                    wrap(DOMParser.prototype, 'parseFromString');
                    wrap(Alpine, 'destroyTree');
                    wrap(htmx, 'swap');
                }''')
                for label in ('Albums', 'Artists', 'Albums', 'Artists'):
                    step = {'action': 'Open ' + label}
                    before = page.evaluate('performance.now()')
                    started = perf_counter()
                    profiler.send('Profiler.start')
                    try:
                        page.locator(f'.topbar nav a[href="/{label.lower()}"]').evaluate('(link) => link.click()')
                        page.wait_for_function('''({path, since}) => window.navigationTimings.some(
                            timing => timing.started >= since && new URL(timing.url).pathname === path)''',
                            arg={'path': '/' + label.lower(), 'since': before})
                        expect(page.locator('main h1')).to_have_text(label)
                        expect(page.locator('#app-page')).not_to_have_attribute('aria-busy', 'true')
                        expect(page.locator('main')).to_have_css('opacity', '1')
                        step.update(harness_seconds=perf_counter() - started,
                            navigation=page.evaluate('''({path, since}) => window.navigationTimings.find(
                                timing => timing.started >= since && new URL(timing.url).pathname === path)''',
                                {'path': '/' + label.lower(), 'since': before}),
                            browser=page.evaluate('''since => ({
                                nodes: document.querySelector('main').querySelectorAll('*').length,
                                rows: document.querySelectorAll('main tbody tr').length,
                                longTasks: window.navigationLongTasks.filter(task => task.start >= since),
                                phases: window.navigationAnalysisPhases.filter(phase => phase.start >= since)
                            })''', before))
                        step['usable'] = True
                    except Exception as error:
                        step.update(seconds_until_failure=perf_counter() - started,
                                    usable=False, error=str(error))
                    finally:
                        profile = profiler.send('Profiler.stop')['profile']
                        report_file(f'navigation-cpu-{len(evidence["steps"])}.json').write_text(json.dumps(profile))
                        evidence['steps'].append(step)
                        output.write_text(json.dumps(evidence, indent=2))
                        page.screenshot(path=report_file('navigation-' + label.lower() + '.png'))
                    assert step['usable'], step
                evidence['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                assert not evidence['errors']
        output.write_text(json.dumps(evidence, indent=2))
