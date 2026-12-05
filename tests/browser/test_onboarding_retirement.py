"""Completed progression stops browser reads across navigation and app restart."""
from contextlib import contextmanager

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.browser_fixtures import _free_port
from tests.conftest import FakeClient
from tests.live_server import LiveServer
from yt_playlist.core.onboarding_progress import MAIN_PATH
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@contextmanager
def running(store):
    account = store.accounts.upsert_account('Main', None, True)
    app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 1000000,
                     background_work=False)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
    with LiveServer(server):
        yield f'http://127.0.0.1:{port}'


def growth_reads(page):
    requests = []
    page.on('request', lambda request: requests.append(request.url)
            if '/home/growth' in request.url or '/home/vibes-access' in request.url else None)
    page.route('https://**', lambda route: route.abort())
    page.route('**/bridge/status', lambda route: route.fulfill(json={'connected': False}))
    return requests


def visit_menu(page, name, tools=False):
    navigation = page.get_by_role('navigation', name='Main navigation')
    toggle = navigation.get_by_role('button', name='Navigation menu')
    if toggle.is_visible():
        toggle.click()
    if tools:
        navigation.get_by_role('button', name='Tools', exact=True).click()
    link = navigation.get_by_role('link', name=name, exact=True).last
    expect(link).to_be_visible()
    page.wait_for_timeout(250)
    link.click()
    if name == 'Home':
        expect(page.locator('.home-dashboard')).to_be_visible()
    else:
        expect(page.get_by_role('heading', name='Taste Model' if name == 'Taste model' else name,
                                exact=True).first).to_be_visible()


@pytest.mark.parametrize('width,height', [(1440, 1000), (1920, 1080)])
def test_completed_home_has_no_growth_requests_after_navigation_reload_and_restart(
        file_backed_store, page, width, height):
    store = file_backed_store
    store.onboarding_progress.record(1, usable=MAIN_PATH)
    page.set_viewport_size({'width': width, 'height': height})
    requests = growth_reads(page)
    page.clock.install()
    with running(store) as url:
        page.goto(url + '/?panel=unlocks#unlocks')
        expect(page.locator('.festival-map')).to_be_visible()
        page.clock.fast_forward(16000)
        page.reload()
        expect(page.locator('.festival-map')).to_be_visible()
        page.clock.fast_forward(16000)
        for name, tools in (('Artists', False), ('Charts', False), ('Taste model', True), ('Enrichment', True)):
            visit_menu(page, name, tools)
            page.clock.fast_forward(16000)
            visit_menu(page, 'Home')
            page.clock.fast_forward(16000)
        assert requests == []
        page.screenshot(path=f'/tmp/tuneconsole-2104-completed-{width}.png', full_page=True)
    # A new Store and application reload the persisted completion flag.
    restarted = Store(store._db_path)
    try:
        restarted.init_schema()
        with running(restarted) as url:
            page.goto(url + '/?panel=unlocks#unlocks')
            expect(page.locator('.festival-map')).to_be_visible()
            page.clock.fast_forward(16000)
            assert requests == []
    finally:
        restarted.conn.close()


def test_incomplete_poll_updates_progress_then_stops_at_completion(file_backed_store, page):
    store = file_backed_store
    store.onboarding_progress.record(1, usable=MAIN_PATH[:-1], setup_complete=True)
    requests = growth_reads(page)
    page.clock.install()
    with running(store) as url:
        page.goto(url + '/?panel=unlocks#unlocks')
        expect(page.locator('.festival-map')).to_be_visible()
        page.wait_for_function("document.querySelector('.home-growth')._x_dataStack[0].refreshing === false")
        page.clock.fast_forward(16000)
        page.wait_for_function("document.querySelector('.home-growth')._x_dataStack[0].refreshing === false")
        assert requests
        store.onboarding_progress.record(2, usable=('recent',))
        page.clock.fast_forward(16000)
        page.wait_for_function("document.querySelector('.home-growth')._x_dataStack[0].growth.complete === true")
        count = len(requests)
        page.clock.fast_forward(32000)
        page.evaluate("document.querySelector('.home-growth').dispatchEvent(new CustomEvent('home-growth-request'))")
        page.wait_for_timeout(100)
        assert len(requests) == count
        page.screenshot(path='/tmp/tuneconsole-2104-incremental.png', full_page=True)
