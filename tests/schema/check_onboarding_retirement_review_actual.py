"""Independent completed-owner browser acceptance on a private C280 snapshot."""
from contextlib import closing, contextmanager
import json
from time import perf_counter
import traceback

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.browser.test_onboarding_retirement import growth_reads
from tests.browser_fixtures import _free_port
from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.onboarding_progress import OnboardingProgress
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app

pytestmark = pytest.mark.browser


@contextmanager
def application(store):
    account = store.accounts.get_master_account().id
    app = create_app(store, lambda: {account: FakeClient()}, background_work=False)
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=_free_port(), log_level='warning'))
    with LiveServer(server):
        yield f'http://127.0.0.1:{server.config.port}'


def navigate(page, name, tools=False):
    navigation = page.get_by_role('navigation', name='Main navigation')
    toggle = navigation.get_by_role('button', name='Navigation menu')
    if toggle.is_visible():
        toggle.click()
    if tools:
        navigation.get_by_role('button', name='Tools', exact=True).click()
    link = navigation.get_by_role('link', name=name, exact=True).last
    expect(link).to_be_visible()
    page.clock.run_for(300)
    link.click()
    target = (page.locator('.home-dashboard') if name == 'Home' else
              page.get_by_role('heading', name='Taste Model' if name == 'Taste model' else name,
                               exact=True).first)
    expect(target).to_be_visible(timeout=30000)


def settle_capture(page, name):
    page.clock.run_for(2000)
    page.locator('main').evaluate('''element => Promise.all(
        element.getAnimations({subtree: true})
          .filter(animation => animation.effect.getComputedTiming().iterations !== Infinity)
          .map(animation => animation.finished))''')
    page.screenshot(path=str(report_file(name)), full_page=True)


def test_completed_owner_navigation_reload_and_new_application(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    # The managed image loads repository sources without an installed wheel.
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    report = {}
    managed_database(report=report)
    requests = growth_reads(page)
    page.clock.install()
    with closing(Store(path).conn) as connection:
        old = connection.execute("SELECT value FROM settings WHERE key='home_main_unlocks_complete_at'").fetchone()
        assert old, 'This case must exercise an owner completed before C281'
        expected = float(old[0])
    store = Store(path)
    with closing(store.conn):
        started = perf_counter()
        store.init_schema()
        report['upgrade_seconds'] = perf_counter() - started
        assert store.onboarding_progress.read()['complete_at'] == expected
        saved = store.onboarding_progress.read()
        report['progress_writes'] = []
        record = OnboardingProgress.record

        def observe_record(owner, now, **values):
            previous = owner.read()
            result = record(owner, now, **values)
            if result != previous:
                report['progress_writes'].append({
                    'changed_facts': sorted(key for key, value in result['facts'].items()
                                            if previous['facts'].get(key) != value),
                    'caller': [f'{frame.filename}:{frame.lineno}:{frame.name}'
                               for frame in traceback.extract_stack(limit=7)[:-1]],
                })
            return result

        monkeypatch.setattr(OnboardingProgress, 'record', observe_record)
        report['visits'] = []
        with application(store) as url:
            for width, height in ((1440, 1000), (1920, 1080)):
                page.set_viewport_size({'width': width, 'height': height})
                page.goto(url)
                expect(page.locator('.home-dashboard')).to_be_visible()
                page.clock.fast_forward(16000)
                settle_capture(page, f'owner-home-{width}.png')
                page.reload()
                expect(page.locator('.home-dashboard')).to_be_visible()
                page.clock.fast_forward(16000)
                for name, tools in (('Artists', False), ('Charts', False), ('Taste model', True), ('Enrichment', True)):
                    navigate(page, name, tools)
                    page.clock.fast_forward(16000)
                    page.clock.run_for(500)
                    report['visits'].append({'screen': name, 'width': width, 'growth_requests': len(requests)})
                    if width == 1440 and tools:
                        settle_capture(page, f'owner-{name.lower().replace(" ", "-")}.png')
                    navigate(page, 'Home')
                    page.clock.fast_forward(16000)
                assert requests == []
            retained = store.onboarding_progress.read()
            assert retained['complete_at'] == saved['complete_at']
            assert set(saved['unlocked']) <= set(retained['unlocked'])
            report['asset_version'] = page.locator('script[src*="account-growth.js"]').get_attribute('src')
            report['browser'] = page.context.browser.version
    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert restarted.onboarding_progress.read()['complete_at'] == expected
        with application(restarted) as url:
            page.goto(url)
            expect(page.locator('.home-dashboard')).to_be_visible()
            page.clock.fast_forward(32000)
            page.evaluate("document.querySelector('.home-growth').dispatchEvent(new CustomEvent('home-growth-request'))")
            page.evaluate("document.querySelector('.home-growth').dispatchEvent(new CustomEvent('home-vibes-access-request'))")
            page.clock.run_for(500)
            assert requests == []
            assert restarted.onboarding_progress.read()['complete_at'] == expected
    report.update(complete_at=expected, growth_requests=requests, restarted=True)
    report_file('owner-retirement-review.json').write_text(json.dumps(report, indent=2) + '\n')
