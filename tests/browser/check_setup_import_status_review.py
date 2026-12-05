"""Inspect normal Setup discovery and settled retained-import status states."""
import hashlib
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.test_setup_browser import (
    live_identity_setup,  # noqa: F401
    test_spotify_transfer_status_keeps_previous_import_date as _status_journey,
)


@pytest.mark.browser
def test_previous_import_date_survives_normal_setup_discovery(
        live_identity_setup, page, request, monkeypatch):
    target = live_identity_setup
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(target.base + '/playlists')
    page.get_by_role('button', name='Tools', exact=True).click()
    expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
    entry = page.get_by_role('link', name='Setup', exact=True)
    expect(entry).to_be_visible()
    page.screenshot(path=output / 'setup-discovery-menu.png')
    entry.click()
    page.get_by_role('tab', name='Import', exact=True).click()
    expect(page.locator('#setup-import-summary')).to_be_visible()

    screenshot = page.screenshot
    observations = []

    def settled_screenshot(*args, **kwargs):
        page.evaluate('''async () => {
            await Promise.all(document.getAnimations().filter(animation =>
                Number.isFinite(animation.effect?.getTiming().iterations))
                .map(animation => animation.finished.catch(() => {})));
        }''')
        kwargs['full_page'] = True
        observations.append({
            'capture': Path(kwargs['path']).name,
            'url': page.url,
            'summary': page.locator('#setup-import-summary').inner_text(),
            'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        })
        return screenshot(*args, **kwargs)

    monkeypatch.setattr(page, 'screenshot', settled_screenshot)
    # Keep all original date/status/action assertions and all three states.
    _status_journey(target, page, request)
    href = page.locator('link[rel="stylesheet"]').get_attribute('href')
    response = page.request.get(target.base + href)
    assert response.status == 200
    observations.append({'stylesheet': href,
                         'sha256': hashlib.sha256(response.body()).hexdigest()})
    (output / 'setup-status-observations.json').write_text(
        json.dumps(observations, indent=2) + '\n')
