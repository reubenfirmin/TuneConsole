"""Independent ordinary-dialog check across delayed readiness for #2004."""
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.radio_ui_support import radio_ui
from tests.browser.test_home_vibe_browser import prepare_controls
from tests.home_fixture_support import browser_store as store
from yt_playlist.core import updatecheck


def _capture(page, path):
    page.evaluate('''async () => {
        await document.fonts.ready;
        await Promise.all(document.getAnimations().filter(animation =>
            Number.isFinite(animation.effect.getComputedTiming().endTime)
        ).map(animation => animation.finished.catch(() => {})));
        await new Promise(requestAnimationFrame);
    }''')
    page.screenshot(path=path, full_page=True)


@pytest.mark.browser
def test_earned_controls_survive_a_late_growth_reply_and_navigation(
        live_app, store, radio_ui, page, output_path):
    destination = Path(output_path)
    destination.mkdir(parents=True, exist_ok=True)
    prepare_controls(store)
    store.settings.set_setting('home_format', 'mixes')
    radio_ui.state = {**radio_ui.ready, 'tuning': {'comfort': .3, 'theme': .7, 'energy': .2}}
    pending, access_requests, growth_requests = [], [], []
    hold = True

    def growth(route):
        growth_requests.append(route.request.url)
        if hold:
            pending.append(route)
        else:
            route.fulfill(status=503)

    page.route('**/home/growth*', growth)
    page.on('request', lambda request: access_requests.append(request.url)
            if '/home/vibes-access' in request.url else None)
    report = {'entry': 'Playlists > Home > Mix tapes and On air tuning',
              'controlled': ['saved one-session earned usage', 'prepared mix candidates',
                             'On Air status/provider artwork', 'late older growth reply',
                             'subsequent growth unavailable'],
              'chromium': page.context.browser.version, 'states': []}
    assert page.goto(live_app + '/playlists').ok
    with page.expect_response(live_app + '/') as opened:
        page.get_by_role('link', name='Home', exact=True).click()
    assert opened.value.ok
    expect(page.locator('.home-growth')).to_be_visible()
    assert account_growth.retained_access(store, 'vibes')

    for width in (1440, 1920):
        page.set_viewport_size({'width': width, 'height': 1080})
        page.get_by_role('tab', name='Mix tapes', exact=True).click()
        page.get_by_role('button', name='Tune these mixes', exact=True).click()
        vibe = page.get_by_role('tab', name='Vibe', exact=True)
        expect(vibe).to_be_visible()
        expect(vibe).to_have_attribute('aria-selected', 'true')
        expect(page.locator('#home-vibe-form')).to_be_visible()
        _capture(page, destination / f'earned-mix-before-growth-{width}.png')
        page.keyboard.press('Escape')

        page.get_by_role('tab', name='On air', exact=True).click()
        expect(page.locator('.radio-session')).to_be_visible()
        page.get_by_role('button', name='Tune streams', exact=True).click()
        energy = page.get_by_role('slider', name='Chill to Full On', exact=True)
        expect(energy).to_be_visible()
        expect(energy).to_have_value('20')
        expect(page.get_by_role('slider', name='Discovery to Comfort')).to_be_visible()
        expect(page.get_by_role('slider', name='Eclectic to Themed')).to_be_visible()
        _capture(page, destination / f'earned-radio-before-growth-{width}.png')

        if hold:
            assert pending, 'The ordinary initial-paint growth request must be held'
            state = page.locator('.home-growth').evaluate('node => Alpine.$data(node).growth')
            report['initial_access'] = state.get('vibes_access')
            assert report['initial_access'] is True
            older = {**state, 'nodes': [], 'vibes_access': False, 'vibes_ready': False}
            hold = False
            with page.expect_response('**/home/growth*') as refreshed:
                for route in pending:
                    route.fulfill(json=older)
            assert refreshed.value.ok
            page.wait_for_function('Alpine.$data(document.querySelector(".home-growth")).refreshing === false')
            expect(energy).to_be_visible()
            expect(energy).to_have_value('20')
            _capture(page, destination / 'earned-radio-after-old-growth.png')
            assert page.locator('.home-growth').evaluate('node => Alpine.$data(node).growth.vibes_access') is True
        report['states'].append({'width': width, 'mix_vibe_visible': True,
                                 'radio_energy': energy.input_value()})
        page.keyboard.press('Escape')

    # A fresh ordinary document must obtain the saved fact again rather than
    # depending on the previous Alpine object's retained true value.
    assert page.reload().ok
    page.get_by_role('button', name='Tune streams', exact=True).click()
    expect(page.get_by_role('slider', name='Chill to Full On')).to_be_visible()
    _capture(page, destination / 'earned-radio-after-reload.png')
    assert not access_requests, 'Earned controls must not wait for the focused fallback either'
    assert not radio_ui.starts and not radio_ui.stops and not radio_ui.errors
    report.update({'focused_access_requests': access_requests, 'growth_requests': growth_requests,
                   'provider_start_count': len(radio_ui.starts), 'provider_stop_count': len(radio_ui.stops),
                   'asset': page.locator('meta[name="app-asset-version"]').get_attribute('content')})
    (destination / 'earned-controls.json').write_text(json.dumps(report, indent=2) + '\n')


@pytest.mark.browser
def test_model_map_describes_the_direct_earned_access_lookup(
        live_app, page, output_path, monkeypatch):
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
    search = page.get_by_role('combobox', name='Find a model or feature')
    report = {'entry': 'Playlists > Tools > Audit > Model map', 'nodes': {}}
    for title, selector, expected in (
        ('On Air session inputs', '.mm-definition > div', 'Read earned Vibes access through an indexed saved-usage lookup'),
        ('Vibe mixes & sound controls', '.mm-location', 'Both dialogs read earned access directly from saved Vibe usage'),
    ):
        search.fill(title)
        page.locator('#mm-results').get_by_role('button', name=title, exact=False).click()
        dialog = page.get_by_role('dialog', name=title, exact=True)
        content = dialog.locator(selector).filter(has_text=expected)
        expect(content).to_have_count(1)
        content.scroll_into_view_if_needed()
        expect(content).to_be_in_viewport()
        report['nodes'][title] = content.inner_text()
        _capture(page, destination / ('earned-access-model-' + str(len(report['nodes'])) + '.png'))
        page.get_by_role('button', name='Close model details', exact=True).click()
    report['asset'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
    (destination / 'earned-access-model.json').write_text(json.dumps(report, indent=2) + '\n')
