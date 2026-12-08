"""Browser regressions for #2258 (On Air polling), #2259 (disabled Mix Tape recovery), and logo asset reload."""
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.radio_ui_support import radio_ui  # noqa: F401
from tests.browser.test_home_restart_browser import home_with_tabs, updating_home  # noqa: F401
from tests.home_fixture_support import browser_store as store  # noqa: F401
from tests.home_restart_support import home_asset_builds  # noqa: F401
from yt_playlist.web.routes.radio_session import build as radio_routes

pytestmark = pytest.mark.browser


@pytest.fixture
def home_pages_only(home_pages_only, monkeypatch):
    from yt_playlist.web import app as webapp

    home_routes = webapp.build_all
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [*home_routes(ctx), radio_routes(ctx)])


def test_stale_unresolved_mix_card_reconciles_and_unlocks_on_reload(home_with_tabs, page):
    reconciled = []
    page.route('https://**', lambda route: route.abort())

    def handle_reconcile(route):
        reconciled.append(route.request.post_data)
        route.fulfill(body='null', content_type='application/json')

    page.route('**/home/generate/reconcile', handle_reconcile)
    page.goto(home_with_tabs + '/?panel=directions#directions')
    card = page.locator('[data-dash="directions"] .gen-card').first
    expect(card.locator('.gen-card-body')).to_be_visible()
    expect(card.locator('.gen-play')).to_be_visible()

    # Seed the exact sessionStorage state left by an interrupted Mix Tape save
    # before a page reload / shift-refresh.
    page.evaluate('''() => {
      const card = document.querySelector('[data-dash="directions"] .gen-card');
      const body = card.querySelector('.gen-card-body');
      const tracks = JSON.parse(body.dataset.tracks);
      const key = generationSelectionKey(card.id, tracks);
      const tuning = generationTuning(card);
      const launchId = 'stale-launch-id-2259';
      sessionStorage.setItem(key, launchId);
      const returnKey = generationReturnKey(card.id, '/', tuning);
      sessionStorage.setItem(returnKey, JSON.stringify({
        id: card.id, name: body.dataset.name, tuning, title: 'Saved Mix',
        returnUrl: location.origin + '/#' + card.id, tracks, launchId,
      }));
      sessionStorage.setItem('tc-mix-return', JSON.stringify({
        id: card.id, returnUrl: location.origin + '/#' + card.id, tuning,
      }));
    }''')

    page.reload(wait_until='domcontentloaded')
    card = page.locator('[data-dash="directions"] .gen-card').first
    expect(card).to_be_visible()
    expect(card.locator('.gen-play')).to_be_enabled(timeout=6000)
    expect(card.locator('.gen-poster')).to_be_enabled()
    expect(card.locator('.gen-refresh')).to_be_enabled()
    assert any('stale-launch-id-2259' in body for body in reconciled)


def test_mix_play_buttons_never_stay_disabled_after_saved_return_reconcile_error_or_bfcache(home_with_tabs, page):
    page.route('https://**', lambda route: route.abort())
    page.goto(home_with_tabs + '/?panel=directions#directions')
    card = page.locator('[data-dash="directions"] .gen-card').first
    expect(card.locator('.gen-play')).to_be_enabled()

    # 1) Already-saved tc-mix-return (with playlist_url) must clear on return instead of locking disabled.
    page.evaluate('''() => {
      const card = document.querySelector('[data-dash="directions"] .gen-card');
      const body = card.querySelector('.gen-card-body');
      const tracks = JSON.parse(body.dataset.tracks);
      const tuning = generationTuning(card);
      const returnKey = generationReturnKey(card.id, '/', tuning);
      sessionStorage.setItem(returnKey, JSON.stringify({
        id: card.id, name: body.dataset.name, tuning, title: 'Already Saved Mix',
        returnUrl: location.origin + '/#' + card.id, tracks, launchId: 'saved-launch-1',
        playlist_url: '/playlist/999',
      }));
      sessionStorage.setItem(generationReturnKey(card.id, '/', ''), JSON.stringify({
        id: card.id, name: body.dataset.name, tuning: '', title: 'Untuned Saved Mix',
        returnUrl: location.origin + '/#' + card.id, tracks, launchId: 'saved-launch-2',
      }));
    }''')
    page.reload(wait_until='domcontentloaded')
    card = page.locator('[data-dash="directions"] .gen-card').first
    expect(card.locator('.gen-play')).to_be_enabled(timeout=4000)
    expect(card.locator('.gen-poster')).to_be_enabled()
    expect(card.locator('.gen-refresh')).to_be_enabled()

    # 2) bfcache pageshow restore after hx-disabled-elt="this" disabled .gen-play must unlock it.
    page.evaluate('''() => {
      const card = document.querySelector('[data-dash="directions"] .gen-card');
      card.querySelector('.gen-play').disabled = true;
      const evt = new Event('pageshow');
      Object.defineProperty(evt, 'persisted', {value: true});
      window.dispatchEvent(evt);
    }''')
    expect(card.locator('.gen-play')).to_be_enabled(timeout=2000)

    # 3) Non-200 /home/generate/reconcile must retry boundedly and recover instead of staying disabled forever.
    reconcile_hits = []
    page.route('**/home/generate/reconcile', lambda route: (
        reconcile_hits.append(route.request.url),
        route.fulfill(status=503, body='unavailable'),
    ))
    page.evaluate('''() => {
      const card = document.querySelector('[data-dash="directions"] .gen-card');
      const body = card.querySelector('.gen-card-body');
      const tracks = JSON.parse(body.dataset.tracks);
      const key = generationSelectionKey(card.id, tracks);
      const tuning = generationTuning(card);
      sessionStorage.setItem(key, 'err-launch-503');
      sessionStorage.setItem(generationReturnKey(card.id, '/', tuning), JSON.stringify({
        id: card.id, name: body.dataset.name, tuning, title: 'Error Mix',
        returnUrl: location.origin + '/#' + card.id, tracks, launchId: 'err-launch-503',
      }));
    }''')
    page.reload(wait_until='domcontentloaded')
    card = page.locator('[data-dash="directions"] .gen-card').first
    expect(card.locator('.gen-play')).to_be_disabled(timeout=4000)
    expect(card.locator('.gen-play')).to_be_enabled(timeout=8000)
    page.wait_for_timeout(1200)
    assert len(reconcile_hits) == 3



def test_on_air_polls_while_streams_pending_during_hidden_tab_and_resumes_on_focus(page, radio_ui, live_app):
    api = radio_ui
    page.add_init_script('''() => {
      window.__tcHidden = false;
      Object.defineProperty(document, 'hidden', { configurable: true, get() { return window.__tcHidden; } });
    }''')
    page.goto(f'{live_app}/?panel=directions')
    page.get_by_role('tab', name='On air', exact=True).click()
    expect(page.locator('.radio-seed').first).to_be_visible()
    page.locator('.radio-seed').first.click()
    expect(page.get_by_role('status', name='Starting radio')).to_be_visible()
    page.wait_for_function('() => true')
    for _ in range(50):
        if api.starts:
            break
        page.wait_for_timeout(100)
    assert api.starts, 'Expected /radio/start request'
    api.state = {**api.ready, 'tracks': api.tracks[:1], 'directions': [], 'position': 0}
    api.starts.pop().fulfill(json={'ok': True, **api.state})
    session = page.locator('.radio-session')
    expect(session).to_be_visible()
    expect(session.locator('.radio-direction-tuning:visible')).to_have_count(4)

    # Simulate extension activating YouTube Music tab while streams are still preparing.
    page.evaluate('''() => {
      window.__tcHidden = true;
      document.dispatchEvent(new Event('visibilitychange'));
    }''')
    api.state = api.ready
    # Streams must still populate while streamsPending is true even if the tab was hidden.
    expect(session.locator('.radio-direction-tuning:visible')).to_have_count(0, timeout=6000)
    expect(session.locator('.radio-direction').nth(1).locator('.radio-direction-heading')).to_be_enabled()

    # Once streams are loaded, hiding pauses polling and returning via focus resumes it.
    status_after_focus = []
    page.on('request', lambda req: status_after_focus.append(req.url) if '/radio/status' in req.url else None)
    page.evaluate('''() => {
      window.__tcHidden = false;
      window.dispatchEvent(new Event('focus'));
    }''')
    page.wait_for_timeout(400)
    assert len(status_after_focus) >= 1


def test_clicking_logo_on_home_hash_reloads_when_shell_or_assets_change(updating_home, page):
    from yt_playlist.web import app as webapp

    page.route('https://**', lambda route: route.abort())
    page.goto(updating_home + '/?panel=directions#directions', wait_until='domcontentloaded')
    expect(page.locator('[data-dash="directions"] .gen-card').first).to_be_visible()
    page.get_by_role('tab', name='On air').click()
    expect(page.locator('[data-dash="radio"] .radio-home')).to_be_visible()
    assert '#radio' in page.url

    old_asset = page.locator('meta[name="app-asset-version"]').get_attribute('content')
    old_shell = page.locator('meta[name="app-shell-version"]').get_attribute('content')
    page.evaluate('window.__beforeLogoReload = true')

    # Modify a persistent shell script in the temporary asset build directory.
    shell_file = Path(webapp.__file__).parent / 'static' / 'app.js'
    shell_file.write_text(shell_file.read_text() + '\nwindow.__shellUpdated = true;\n')

    page.locator('.topbar a.brand').click()
    page.wait_for_function('() => window.__beforeLogoReload === undefined && window.__shellUpdated === true', timeout=10000)
    expect(page.locator('#app-page')).to_be_visible()
    assert page.locator('meta[name="app-asset-version"]').get_attribute('content') != old_asset
    assert page.locator('meta[name="app-shell-version"]').get_attribute('content') != old_shell
