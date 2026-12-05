"""Independent inspection of On Air's changed rest explanation."""
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from yt_playlist.core import updatecheck


@pytest.mark.browser
def test_on_air_rest_dependency_from_ordinary_tools(live_app, page, output_path, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    destination = Path(output_path)
    destination.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1440, 'height': 1100})
    assert page.goto(live_app + '/playlists').ok
    page.get_by_role('button', name='Tools', exact=True).click()
    menu = page.locator('.tools-pop')
    expect(menu).to_have_css('opacity', '1')
    audit = menu.get_by_role('link', name='Audit', exact=True)
    expect(audit).to_be_visible()
    page.screenshot(path=destination / 'radio-rest-tools.png')
    audit.click()
    page.locator('.audit-tabs').get_by_role('link', name='Model map', exact=True).click()
    expect(page.locator('#mm-canvas')).to_have_attribute('data-settled', 'true')
    page.get_by_role('combobox', name='Find a model or feature').fill('On Air ranker')
    page.locator('#mm-results').get_by_role('button', name='On Air ranker', exact=False).click()
    panel = page.get_by_role('dialog', name='On Air ranker', exact=True)
    explanation = panel.get_by_text('Energy controls the mix balance', exact=False)
    expect(explanation).to_contain_text('regains drawing weight with elapsed rest')
    expect(explanation).to_contain_text('independently of the capped final-score penalty')
    expect(explanation).to_contain_text('one rested alternative preserves its ordinary chance')
    explanation.scroll_into_view_if_needed()
    expect(explanation).to_be_in_viewport()
    page.screenshot(path=destination / 'radio-rest-model.png')
    (destination / 'radio-rest-map.json').write_text(json.dumps({
        'entry': 'Playlists > Tools > Audit > Model map > On Air ranker',
        'asset': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        'explanation': explanation.inner_text(),
        'data': 'isolated fixture; model definition is independent of Library data',
    }, indent=2))
