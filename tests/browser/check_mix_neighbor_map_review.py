"""Inspect the changed Mix Tape input explanation through its normal menu."""
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from yt_playlist.core import updatecheck


@pytest.mark.browser
def test_related_mix_group_dependency_is_readable(live_app, page, output_path, monkeypatch):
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
    page.screenshot(path=destination / 'mix-neighbor-tools.png')
    audit.click()
    page.locator('.audit-tabs').get_by_role('link', name='Model map', exact=True).click()
    expect(page.locator('#mm-canvas')).to_have_attribute('data-settled', 'true')
    page.get_by_role('combobox', name='Find a model or feature').fill('Mix Tape assembly')
    page.locator('#mm-results').get_by_role('button', name='Mix Tape assembly', exact=False).click()
    panel = page.get_by_role('dialog', name='Mix Tape assembly', exact=True)
    connection = panel.locator('.mm-connection[data-inspect="groups"]')
    expect(connection).to_contain_text('Draw a starting group by its allocation before assembling tracks')
    expect(connection).to_contain_text('Read its connections only when artist or album pressure requires borrowing')
    expect(connection).to_contain_text('Keep current eligibility, Vibe and version exclusions')
    connection.scroll_into_view_if_needed()
    expect(connection).to_be_in_viewport()
    page.screenshot(path=destination / 'mix-neighbor-input-visible.png')
    (destination / 'mix-neighbor-map.json').write_text(json.dumps({
        'entry': 'Playlists > Tools > Audit > Model map > Mix Tape assembly',
        'asset': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        'connection': connection.inner_text(),
        'data': 'isolated fixture; this definition does not depend on Library data',
    }, indent=2))


@pytest.mark.browser
@pytest.mark.parametrize(('title', 'phrases'), [
    ('Sparse musical neighbors', [
        'Serving uses indexed reads for the group or displayed groups it needs',
        'The worker revisits bounded recording slices',
    ]),
    ('Prepared On Air pools', [
        'Read reserves and supported crossings only for groups the session needs',
        'saved queues keep their already committed songs',
    ]),
])
def test_targeted_group_ownership_is_visible(live_app, page, output_path, monkeypatch, title, phrases):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    destination = Path(output_path)
    destination.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1440, 'height': 1100})
    assert page.goto(live_app + '/playlists').ok
    page.get_by_role('button', name='Tools', exact=True).click()
    menu = page.locator('.tools-pop')
    expect(menu).to_have_css('opacity', '1')
    menu.get_by_role('link', name='Audit', exact=True).click()
    page.locator('.audit-tabs').get_by_role('link', name='Model map', exact=True).click()
    expect(page.locator('#mm-canvas')).to_have_attribute('data-settled', 'true')
    page.get_by_role('combobox', name='Find a model or feature').fill(title)
    page.locator('#mm-results').get_by_role('button', name=title, exact=False).click()
    panel = page.get_by_role('dialog', name=title, exact=True)
    for index, phrase in enumerate(phrases):
        paragraph = panel.get_by_text(phrase, exact=False)
        expect(paragraph).to_have_count(1)
        paragraph.scroll_into_view_if_needed()
        expect(paragraph).to_be_in_viewport()
        page.screenshot(path=destination / f'targeted-definition-{index}.png')
    (destination / 'targeted-definition.json').write_text(json.dumps({
        'entry': 'Playlists > Tools > Audit > Model map > ' + title,
        'asset': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        'definition': panel.inner_text(),
        'data': 'isolated fixture; static model definition',
    }, indent=2))
