"""Inspect the changed On Air maintenance definition through ordinary navigation."""
import hashlib
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.test_model_admin_browser import settled


@pytest.mark.browser
def test_radio_definition_matches_the_native_anchor(live_app, page, request):
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1440, 'height': 1100})
    page.goto(live_app + '/playlists')
    page.get_by_role('button', name='Tools', exact=True).click()
    expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
    audit = page.locator('.tools-pop').get_by_role('link', name='Audit', exact=True)
    expect(audit).to_be_visible()
    page.screenshot(path=output / 'radio-audit-discovery.png', full_page=True)
    audit.click()
    page.locator('.audit-tabs').get_by_role('link', name='Model map', exact=True).click()
    settled(page)
    page.screenshot(path=output / 'radio-model-map.png', full_page=True)
    page.get_by_role('combobox', name='Find a model or feature').fill('On Air session inputs')
    page.locator('#mm-results').get_by_role('button', name='On Air session inputs', exact=False).click()
    panel = page.get_by_role('dialog', name='On Air session inputs', exact=True)
    expect(panel).to_be_visible()
    page.screenshot(path=output / 'radio-definition-overview.png', full_page=True)
    panel.locator('.mm-sources').get_by_text('Implementation references', exact=True).click()
    expect(panel).to_contain_text('A unique exact current video anchors its saved occurrence')
    expect(panel).to_contain_text('repeated videos and counterpart matches still require an unambiguous saved slot')
    expect(panel).to_contain_text('An explicit tail replacement arms the companion before changing saved occurrences')
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 1100})
        panel.get_by_text('A unique exact current video anchors its saved occurrence', exact=False).scroll_into_view_if_needed()
        assert panel.evaluate('dialog => dialog.scrollWidth <= dialog.clientWidth')
        page.screenshot(path=output / f'radio-definition-maintenance-{width}.png', full_page=True)
    script = page.locator('script[src^="/static/model-admin.js?"]').get_attribute('src')
    served = page.request.get(live_app + script)
    assert served.ok
    (output / 'radio-definition-receipt.json').write_text(json.dumps({
        'url': page.url,
        'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        'script': script, 'served_sha256': hashlib.sha256(served.body()).hexdigest(),
        'definition_text': panel.inner_text(),
    }, indent=2) + '\n')
