"""Exercise panel failures with the real shell and shared HTMX recovery."""
from pathlib import Path

import pytest
from playwright.sync_api import expect


@pytest.mark.parametrize('failure', ['server', 'connection'])
def test_vibes_failure_releases_loading_and_recovers_in_place(live_app, page, request, failure):
    errors = []
    dialogs = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('dialog', lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
    unavailable = True
    attempts = []

    def panel_response(route):
        attempts.append(route.request.url)
        if unavailable:
            if failure == 'server':
                route.fulfill(status=500, body='Internal Server Error')
            else:
                route.abort('connectionfailed')
        else:
            route.continue_()

    page.route('**/taste/panels/vibes', panel_response)
    page.goto(live_app + '/taste#vibes')
    panel = page.locator('#taste-vibes-panel .taste-panel-content')
    retry = panel.get_by_role('button', name='Try again')
    expect(retry).to_be_visible()
    expect(panel.get_by_text('Loading Vibes…', exact=True)).not_to_be_visible()
    expect(panel).not_to_contain_text('Internal Server Error')
    expect(panel).not_to_contain_text('Could not load')
    assert page.url.endswith('/taste#vibes')
    page.screenshot(path=Path(request.config.getoption('output')) / f'vibes-{failure}-retry.png')

    # A quiet retry must recover without replacing the document or tab state.
    page.evaluate('window.panelDocument = document')
    unavailable = False
    expect(panel.get_by_role('heading', name='Vibe fit', exact=True)).to_be_visible(timeout=10000)
    expect(retry).to_have_count(0)
    assert len(attempts) >= 2
    assert page.evaluate('window.panelDocument === document')
    assert page.url.endswith('/taste#vibes')

    # Once useful content exists, a failed refresh must leave it intact; the
    # initial placeholder's failure handler must not alter nested panel controls.
    unavailable = True
    status = panel.evaluate("""el => new Promise(resolve => {
      el.addEventListener('htmx:afterRequest', event => resolve(event.detail.xhr.status), {once: true});
      htmx.trigger(el, 'taste-retry');
    })""")
    assert status == (500 if failure == 'server' else 0)
    expect(panel.get_by_role('heading', name='Vibe fit', exact=True)).to_be_visible()
    page.get_by_role('tab', name='Taste profile', exact=True).click()
    expect(page.get_by_role('heading', name='How recommendation layers work')).to_be_visible()
    page.get_by_role('tab', name='Vibes', exact=True).click()
    expect(panel.get_by_role('heading', name='Vibe fit', exact=True)).to_be_visible()

    # The existing control also supports an immediate retry after initial failure.
    page.reload()
    expect(retry).to_be_visible()
    unavailable = False
    retry.click()
    expect(panel.get_by_role('heading', name='Vibe fit', exact=True)).to_be_visible()
    assert errors == []
    assert dialogs == []
