"""Inspect the recurring model definition through ordinary audit navigation."""
import hashlib
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.test_model_admin_browser import settled


@pytest.mark.browser
def test_recurring_definition_explains_completed_and_next_passes(live_app, page, request):
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1440, 'height': 1100})
    page.goto(live_app + '/playlists')
    page.get_by_role('button', name='Tools', exact=True).click()
    expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
    entry = page.locator('.tools-pop').get_by_role('link', name='Audit', exact=True)
    expect(entry).to_be_visible()
    page.screenshot(path=output / 'patterns-audit-discovery.png', full_page=True)
    entry.click()
    page.locator('.audit-tabs').get_by_role('link', name='Model map', exact=True).click()
    settled(page)
    page.screenshot(path=output / 'patterns-model-map.png', full_page=True)
    page.get_by_role('combobox', name='Find a model or feature').fill('Listening patterns')
    page.locator('#mm-results').get_by_role('button', name='Listening patterns', exact=False).click()
    panel = page.get_by_role('dialog', name='Listening patterns', exact=True)
    expect(panel).to_be_visible()
    page.screenshot(path=output / 'patterns-definition-overview.png', full_page=True)
    references = panel.locator('.mm-sources')
    references.get_by_text('Implementation references', exact=True).click()
    expect(panel).to_contain_text('Save each completed replay even if new evidence arrived')
    expect(panel).to_contain_text('Responses beyond the captured time retain the prior ledger position')
    expect(panel).to_contain_text('even when the latest event ID is unchanged')
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 1100})
        panel.get_by_text('Evidence across dated sessions informs the next decision.', exact=False).scroll_into_view_if_needed()
        assert panel.evaluate('dialog => dialog.scrollWidth <= dialog.clientWidth')
        page.screenshot(path=output / f'patterns-definition-cutoff-{width}.png', full_page=True)
    href = page.locator('script[src^="/static/model-admin.js?"]').get_attribute('src')
    served = page.request.get(live_app + href)
    assert served.ok
    (output / 'patterns-definition-receipt.json').write_text(json.dumps({
        'url': page.url,
        'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        'model_script': href,
        'served_sha256': hashlib.sha256(served.body()).hexdigest(),
        'definition_text': panel.inner_text(),
        'data': 'Current private fixture app; model definition is independent of Library data',
    }, indent=2) + '\n')
