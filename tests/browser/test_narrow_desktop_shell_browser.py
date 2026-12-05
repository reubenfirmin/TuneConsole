"""Navigation and playback remain usable in a narrow desktop window."""
from pathlib import Path

import pytest
from playwright.sync_api import expect


@pytest.mark.parametrize('width', [800, 1024])
def test_narrow_desktop_navigation_and_floating_player(live_app, page, request, width):
    page.set_viewport_size({'width': width, 'height': 900})
    current = {'video_id': 'current-song', 'title': 'Everything in Its Right Place',
               'artist': 'Radiohead', 'paused': False, 'snapshot_age': 0,
               'position': 40, 'duration': 240, 'thumbnail': '/shell-cover.svg'}
    page.route('**/shell-cover.svg', lambda route: route.fulfill(content_type='image/svg+xml', body=(
        '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64">'
        '<rect width="64" height="64" fill="#ad493c"/>'
        '<path d="M0 45 20 20 43 45 64 12V64H0Z" fill="#e7cfb0"/></svg>')))
    page.route('**/bridge/status', lambda route: route.fulfill(json={
        'connected': True, 'now_playing': current}))

    def toggle(route):
        current['paused'] = not current['paused']
        route.fulfill(json={'ok': True, 'paused': current['paused']})

    page.route('**/now-playing/toggle?*', toggle)
    page.goto(live_app + '/setup')
    bar = page.locator('.topbar')
    card = page.locator('.global-now-playing')
    expect(card.locator('.hs-now-title')).to_have_text(current['title'])
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=output / f'narrow-shell-{width}.png')

    menu = bar.get_by_role('button', name='Navigation menu', exact=True)
    expect(menu).to_be_visible()
    expect(bar.get_by_role('link', name='Home', exact=True)).to_be_visible()
    search = bar.get_by_role('button', name='Search music…', exact=True)
    expect(search).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    box = card.bounding_box()
    assert box['x'] < 32 and box['width'] <= 352
    assert box['y'] > 600 and box['y'] + box['height'] <= 900
    assert search.bounding_box()['height'] < 50
    for name in ('Pause', 'Next / skip', 'Like', 'Dislike and skip'):
        expect(card.get_by_role('button', name=name, exact=True)).to_be_in_viewport()
    player = card.element_handle()

    menu.click()
    expect(menu).to_have_attribute('aria-expanded', 'true')
    panel = bar.locator('#app-navigation-menu')
    for name in ('Playlists', 'Artists', 'Albums', 'Charts', 'Clusters', 'Road Trip', 'Privacy'):
        expect(panel.get_by_role('link', name=name, exact=True)).to_be_visible()
    panel.get_by_role('button', name='Tools', exact=True).click()
    expect(panel.locator('.tools-pop')).to_have_css('opacity', '1')
    expect(panel.get_by_role('link', name='Setup', exact=True)).to_have_class('active')
    page.screenshot(path=output / f'narrow-menu-{width}.png')
    panel.get_by_role('link', name='Enrichment', exact=True).click()
    expect(page).to_have_url(live_app + '/enrich')
    expect(panel).to_be_hidden()
    assert player.evaluate('node => node.isConnected')
    menu.click()
    panel.get_by_role('button', name='Tools', exact=True).click()
    expect(panel.get_by_role('link', name='Enrichment', exact=True)).to_have_class('active')
    page.keyboard.press('Escape')
    expect(panel).to_be_hidden()
    expect(menu).to_be_focused()
    menu.click()
    page.get_by_role('heading', name='Enrichment', exact=True).click()
    expect(panel).to_be_hidden()

    search.click()
    expect(page.get_by_role('dialog', name='Search music', exact=True)).to_be_visible()
    page.get_by_role('button', name='Close music search', exact=True).click()
    for action, next_action in (('Pause', 'Play'), ('Play', 'Pause')):
        with page.expect_response('**/now-playing/toggle?*'):
            card.get_by_role('button', name=action, exact=True).click()
        expect(card.get_by_role('button', name=next_action, exact=True)).to_be_visible()

    page.evaluate('window.scrollTo({top: document.documentElement.scrollHeight, behavior: "instant"})')
    page.wait_for_function('window.scrollY + innerHeight >= document.documentElement.scrollHeight - 1')
    assert page.locator('main summary').last.bounding_box()['y'] < card.bounding_box()['y']
    page.screenshot(path=output / f'narrow-content-{width}.png')
    menu.click()
    panel.get_by_role('button', name='Tools', exact=True).click()
    panel.get_by_role('link', name='Local MCP', exact=True).scroll_into_view_if_needed()
    expect(panel.get_by_role('link', name='Local MCP', exact=True)).to_be_in_viewport()
    panel.get_by_role('link', name='Privacy', exact=True).click()
    expect(page).to_have_url(live_app + '/privacy')
    expect(panel).to_be_hidden()
    page.set_viewport_size({'width': 1440, 'height': 1000})
    expect(menu).to_be_hidden()
    expect(page.locator('.sidebar-dock-slot .global-now-playing')).to_be_visible()
    expect(bar.get_by_role('link', name='Playlists', exact=True)).to_be_visible()
    assert player.evaluate('node => node.isConnected')
    page.set_viewport_size({'width': width, 'height': 900})
    expect(page.locator('.global-now-playing-slot .global-now-playing')).to_be_visible()
    assert player.evaluate('node => node.isConnected')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    bar.get_by_role('link', name='Home', exact=True).click()
    expect(page.locator('main.page-home')).to_be_visible()
    expect(page.locator('.global-now-playing-slot')).to_have_css('position', 'fixed')
    assert player.evaluate('node => node.isConnected')

    # Recaps and generation screens retain their full-width playback controls.
    page.evaluate('''() => {
        document.body.classList.add('app-standalone');
        dispatchEvent(new Event('app-page-changed'));
    }''')
    page.wait_for_function('''() => document.querySelector('.global-now-playing')
        .getBoundingClientRect().width > innerWidth / 2''')
    for name in ('Pause', 'Next / skip', 'Like', 'Dislike and skip'):
        expect(card.get_by_role('button', name=name, exact=True)).to_be_in_viewport()
    page.evaluate('''() => {
        document.body.classList.remove('app-standalone');
        dispatchEvent(new Event('app-page-changed'));
    }''')
    expect(card).to_be_visible()
    assert player.evaluate('node => node.isConnected')


@pytest.mark.parametrize('destination', ['/model-admin', '/schema-admin'])
def test_narrow_desktop_maps_leave_room_for_the_player(live_app, page, request, destination):
    page.set_viewport_size({'width': 1024, 'height': 900})
    page.route('**/bridge/status', lambda route: route.fulfill(json={
        'connected': True, 'now_playing': {'video_id': 'map-song', 'title': 'Current song',
                                         'artist': 'Artist', 'paused': False, 'snapshot_age': 0}}))
    page.goto(live_app + destination)
    card = page.locator('.global-now-playing')
    expect(card.locator('.hs-now-title')).to_have_text('Current song')
    page.wait_for_function('''() => {
        const main = document.querySelector('main').getBoundingClientRect();
        const bar = document.querySelector('.topbar').getBoundingClientRect();
        const player = document.querySelector('.global-now-playing').getBoundingClientRect();
        return main.top >= bar.bottom - 1 && main.bottom <= player.top + 1;
    }''')
    page.screenshot(path=Path(request.config.getoption('output')) / f'narrow{destination}.png')
