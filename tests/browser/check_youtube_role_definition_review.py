"""Inspect search-role provenance through ordinary Model map navigation."""
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.test_model_admin_browser import settled


@pytest.mark.browser
def test_youtube_roles_are_visible_in_metadata_definition(live_app, page, request):
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1440, 'height': 1100})
    page.goto(live_app + '/playlists')
    page.get_by_role('button', name='Tools', exact=True).click()
    menu = page.locator('.tools-pop')
    expect(menu).to_have_css('opacity', '1')
    audit = menu.get_by_role('link', name='Audit', exact=True)
    expect(audit).to_be_visible()
    page.screenshot(path=output / 'youtube-roles-tools.png', full_page=True)
    audit.click()
    page.locator('.audit-tabs').get_by_role('link', name='Model map', exact=True).click()
    settled(page)
    page.screenshot(path=output / 'youtube-roles-model-map.png', full_page=True)
    page.get_by_role('combobox', name='Find a model or feature').fill('Metadata reconciliation')
    page.locator('#mm-results').get_by_role('button', name='Metadata reconciliation', exact=False).click()
    panel = page.get_by_role('dialog', name='Metadata reconciliation', exact=True)
    expect(panel).to_be_visible()
    page.screenshot(path=output / 'youtube-roles-metadata-overview.png', full_page=True)
    panel.locator('.mm-sources').get_by_text('Implementation references', exact=True).click()
    phrase = 'The YouTube integration retains explicit provider credit roles'
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 1100})
        bounds = panel.evaluate("""async (dialog, phrase) => {
            const walker = document.createTreeWalker(dialog, NodeFilter.SHOW_TEXT);
            let node;
            while (node = walker.nextNode()) {
                const at = node.textContent.indexOf(phrase);
                if (at < 0) continue;
                const range = document.createRange();
                range.setStart(node, at);
                range.setEnd(node, at + phrase.length);
                const view = dialog.getBoundingClientRect();
                dialog.scrollBy({top: range.getBoundingClientRect().top - view.top - 150,
                                 behavior: 'instant'});
                await new Promise(requestAnimationFrame);
                const after = range.getBoundingClientRect();
                return {top: after.top, bottom: after.bottom,
                        visible: after.top >= view.top && after.bottom <= view.bottom};
            }
            throw new Error('Missing role definition');
        }""", phrase)
        assert bounds['visible'], bounds
        expect(panel).to_contain_text('leaves unspecified roles unclassified')
        expect(panel).to_contain_text('Matching that inferred description requires measured durations on both sides')
        expect(panel).to_contain_text('Genuine performer credits are preserved regardless of video type')
        assert panel.evaluate('dialog => dialog.scrollWidth <= dialog.clientWidth')
        page.screenshot(path=output / f'youtube-roles-definition-{width}.png', full_page=True)
    (output / 'youtube-roles-runtime.json').write_text(json.dumps({
        'url': page.url,
        'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        'definition': panel.inner_text(),
    }, indent=2) + '\n')
