"""Normal navigation on the actual library while the private writer is occupied."""
from contextlib import closing, ExitStack
import json
import threading
from time import perf_counter

import pytest
from playwright.sync_api import expect
import uvicorn

from tests.browser_fixtures import _free_port
from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.web.app import create_app

pytestmark = pytest.mark.browser


def test_actual_visible_navigation_while_writer_transaction_is_held(page, monkeypatch):
    report = {'controlled': 'Private app, fake disconnected provider, held writer transaction',
              'navigation': [], 'http_errors': [], 'page_errors': []}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.on('pageerror', lambda error: report['page_errors'].append(str(error)))
    page.on('response', lambda response: report['http_errors'].append(
        {'url': response.url, 'status': response.status}) if response.status >= 400 else None)
    output = report_file('navigation-coordinator-review.json')
    store = Store(path)
    entered, release = threading.Event(), threading.Event()
    running = None
    with closing(store.conn):
        store.init_schema()
        report['captured_onboarding'] = store.onboarding_progress.read()
        store.settings.set_setting('review_navigation_committed', 'original')
        account = store.accounts.get_master_account().id
        app = create_app(store, lambda: {account: FakeClient()}, background_work=False)
        ctx = app.state.ctx
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=_free_port(),
                                               log_level='warning'))

        @finalizer
        def held_writer():
            with store._lock:
                store.conn.execute("UPDATE settings SET value='pending' "
                                   "WHERE key='review_navigation_committed'")
                entered.set()
                try:
                    assert release.wait(120), 'Review did not release the private writer'
                finally:
                    store.conn.rollback()

        try:
            with ExitStack() as resources:
                resources.enter_context(LiveServer(server))
                resources.callback(release.set)
                url = f'http://127.0.0.1:{server.config.port}'
                page.goto(url)
                expect(page.get_by_role('navigation', name='Main navigation')).to_be_visible(timeout=30000)
                welcome = page.get_by_role('dialog', name='A better way to listen to music.', exact=True)
                if welcome.is_visible():
                    page.screenshot(path=str(report_file('navigation-captured-welcome.png')))
                    welcome.get_by_role('button', name='Explore my festival', exact=True).click()
                    expect(welcome).to_be_hidden()
                for phase in ('idle', 'writer-held'):
                    if phase == 'writer-held':
                        running = ctx.work.start_worker(held_writer)
                        assert entered.wait(10)
                    for name, route, tools in (
                        ('Artists', '/artists', False), ('Charts', '/charts', False),
                        ('Taste model', '/taste', True), ('Enrichment', '/enrich', True),
                    ):
                        navigation = page.get_by_role('navigation', name='Main navigation')
                        toggle = navigation.get_by_role('button', name='Navigation menu')
                        if toggle.is_visible():
                            toggle.click()
                        if tools:
                            navigation.get_by_role('button', name='Tools', exact=True).click()
                        link = navigation.get_by_role('link', name=name, exact=True).last
                        expect(link).to_be_visible()
                        page.wait_for_timeout(300)  # Let the existing menu transition settle.
                        if phase == 'writer-held' and name == 'Taste model':
                            page.screenshot(path=str(report_file('navigation-tools-open.png')))
                        started = perf_counter()
                        with page.expect_response(url + route) as response:
                            link.click()
                        assert response.value.status == 200, (phase, route)
                        heading = 'Taste Model' if name == 'Taste model' else name
                        expect(page.get_by_role('heading', name=heading, exact=True).first).to_be_visible(
                            timeout=30000)
                        heading_seconds = perf_counter() - started
                        if name == 'Taste model':
                            expect(page.get_by_role('heading', name='Your Library by genre',
                                                    exact=True)).to_be_visible(timeout=30000)
                        expect(page.locator('main')).not_to_be_empty()
                        row = {'phase': phase, 'screen': name, 'url': page.url,
                               'seconds_to_heading': heading_seconds,
                               'seconds_to_content': perf_counter() - started,
                               'main_text': page.locator('main').inner_text()}
                        if running is not None:
                            assert not running.done(), route
                            row['writer_still_held'] = True
                        report['navigation'].append(row)
                        page.wait_for_timeout(350)
                        page.screenshot(path=str(report_file(
                            f'navigation-{phase}-{name.lower().replace(" ", "-")}.png')))
                        output.write_text(json.dumps(report, indent=2) + '\n')
                report['browser'] = page.context.browser.version
                assert report['page_errors'] == []
        finally:
            release.set()
            if running is not None:
                running.result(10)
            output.write_text(json.dumps(report, indent=2) + '\n')
        assert store.settings.get_setting('review_navigation_committed') == 'original'
