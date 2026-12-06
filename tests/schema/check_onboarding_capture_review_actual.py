"""Inspect captured completion before opening the ordinary private Home page."""
from contextlib import closing
import hashlib
import json
import socket
from threading import RLock

import pytest
from playwright.sync_api import expect
import uvicorn

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core.onboarding_progress import MAIN_PATH, OnboardingProgress
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_captured_completed_owner_opens_home_without_setup(page, monkeypatch):
    report = {'scope': 'Private captured actual library; providers controlled; no audio actions'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    destination = report_file('2138-captured-completion.json')
    progress = OnboardingProgress(path.with_name(path.name + '.onboarding'), RLock())
    try:
        # Observe the capture before migrations or startup can repair it.
        raw = progress.path.read_bytes()
        saved = progress.read()
        report.update(captured_sha256=hashlib.sha256(raw).hexdigest(), captured_bytes=len(raw),
                      captured_state=saved)
        assert saved['setup_complete'] is True
        assert saved['complete_at'] == 1792724762.2716014
        assert set(MAIN_PATH) <= set(saved['unlocked'])
        monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
        with closing((store := Store(path)).conn):
            store.init_schema()
            assert store.onboarding_progress.read() == saved
            account = store.accounts.get_master_account().id
            app = create_app(store, lambda: {account: FakeClient()}, background_work=False)
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                base = f'http://127.0.0.1:{listener.getsockname()[1]}'
                server = uvicorn.Server(uvicorn.Config(app, log_level='warning'))
                with LiveServer(server, sockets=[listener]):
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.set_viewport_size({'width': 1600, 'height': 1000})
                    response = page.goto(base + '/')
                    assert response.status == 200
                    expect(page.locator('main #home')).to_be_visible(timeout=30000)
                    expect(page.locator('main')).to_have_css('opacity', '1')
                    expect(page.locator('main.page-setup')).to_have_count(0)
                    expect(page.locator('#onboarding-feed')).to_have_count(0)
                    expect(page.get_by_role('button', name='Explore my festival', exact=True)).to_have_count(0)
                    page.screenshot(path=report_file('2138-completed-home-entry.png'), full_page=True)
                    report['home_areas'] = page.get_by_role('tablist', name='Home areas').inner_text()
                    report['growth'] = page.request.get(base + '/home/growth').json()
                    assert report['growth']['complete'] is True
                    for width in (1600, 1920):
                        page.set_viewport_size({'width': width, 'height': 1080})
                        page.screenshot(path=report_file(f'2138-completed-home-{width}.png'), full_page=True)
                    report.update(asset_version=page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                                  page_errors=errors, final_state=store.onboarding_progress.read())
                    assert report['final_state']['setup_complete'] is True
                    assert report['final_state']['complete_at'] == saved['complete_at']
                    assert set(saved['unlocked']) <= set(report['final_state']['unlocked'])
                    assert not errors, errors
    finally:
        destination.write_text(json.dumps(report, indent=2))
