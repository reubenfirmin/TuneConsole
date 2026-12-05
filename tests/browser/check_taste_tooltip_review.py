"""Exercise the original tooltip journey through ordinary feature discovery."""
import hashlib
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser import test_taste_groups_browser as original


@pytest.mark.browser
@pytest.mark.parametrize('width', [1440, 1024])
def test_existing_tooltips_through_tools(live_app, store, page, width, request, monkeypatch):
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    goto = page.goto
    discoveries = []

    def discover(url, **kwargs):
        if url != live_app + '/taste#generated':
            return goto(url, **kwargs)
        goto(live_app + '/playlists')
        tools = page.get_by_role('button', name='Tools', exact=True)
        if not tools.is_visible():
            page.get_by_role('button', name='Navigation menu', exact=True).click()
        tools.click()
        expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
        entry = page.locator('.tools-pop').get_by_role('link', name='Taste model', exact=True)
        expect(entry).to_be_visible()
        page.screenshot(path=output / f'taste-tools-{width}.png', full_page=True)
        entry.click()
        page.get_by_role('tab', name='Listening choices', exact=True).click()
        expect(page.locator('#taste-generated-panel')).to_be_visible()
        discoveries.append(page.url)
        page.screenshot(path=output / f'taste-listening-full-{width}.png', full_page=True)

    monkeypatch.setattr(page, 'goto', discover)
    original.test_mix_groups_explain_composition_and_choice_uncertainty(
        live_app, store, page, width, request)
    assert len(discoveries) == 1
    source = Path('tests/browser/test_taste_groups_browser.py')
    (output / f'taste-tooltip-receipt-{width}.json').write_text(json.dumps({
        'discovery': discoveries,
        'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        'browser_version': page.context.browser.version,
        'original_test_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
        'scope': 'Original complete journey and assertions; controlled historical groups; ordinary Tools entry',
    }, indent=2) + '\n')
