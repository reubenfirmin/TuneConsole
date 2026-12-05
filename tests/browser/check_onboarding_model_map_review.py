"""Independent navigation to the changed onboarding and Vibe definitions."""
import json
from pathlib import Path

from playwright.sync_api import expect

from tests.browser.test_model_admin_browser import settled


def test_saved_progress_dependencies_are_visible_from_the_model_map(live_app, page, request):
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1440, 'height': 1100})
    page.goto(live_app + '/playlists')
    page.get_by_role('button', name='Tools', exact=True).click()
    menu = page.locator('.tools-pop')
    expect(menu).to_have_css('opacity', '1')
    menu.get_by_role('link', name='Audit', exact=True).click()
    page.locator('.audit-tabs').get_by_role('link', name='Model map', exact=True).click()
    settled(page)
    page.screenshot(path=output / 'onboarding-model-map.png', full_page=True)
    inspected = []
    for title, phrase in (
            ('Mixtapes', 'Home returns navigation and a skeleton first; its selected Mix tapes fragment assembles four mixes.'),
            ('Onboarding & starter library', 'completed accounts stop polling it.'),
            ('Vibe mixes & sound controls', 'Both dialogs read earned access from the onboarding progress file.'),
            ('On Air session inputs', 'opening Tune streams does not build readiness output.')):
        page.get_by_role('combobox', name='Find a model or feature').fill(title)
        page.locator('#mm-results').get_by_role('button', name=title, exact=False).click()
        dialog = page.get_by_role('dialog', name=title, exact=True)
        expect(dialog).to_be_visible()
        expect(dialog).to_contain_text(phrase)
        text = dialog.inner_text()
        label = dialog.get_by_text(phrase, exact=False).last
        label.scroll_into_view_if_needed()
        dialog.evaluate('''async dialog => {
            await Promise.all(dialog.getAnimations({subtree: true})
                .filter(animation => animation.effect.getComputedTiming().iterations !== Infinity)
                .map(animation => animation.finished));
        }''')
        assert dialog.evaluate('dialog => dialog.scrollWidth <= dialog.clientWidth')
        page.screenshot(path=output / f'onboarding-definition-{len(inspected)}.png', full_page=True)
        inspected.append({'title': title, 'text': text})
        page.keyboard.press('Escape')
        expect(dialog).to_be_hidden()
    (output / 'onboarding-model-runtime.json').write_text(json.dumps({
        'url': page.url,
        'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        'definitions': inspected,
    }, indent=2) + '\n')
