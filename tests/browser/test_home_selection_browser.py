"""Attention items remain available without choosing Home for the listener."""
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.home_fixture_support import browser_store as store, returning_listener
from tests.onboarding_support import publish_personal_album
from yt_playlist.web.spotify_import import load_job, save_job


def _settled_capture(page, path):
    page.mouse.move(1400, 20)
    page.evaluate('''async () => {
        await document.fonts.ready;
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }''')
    page.wait_for_function('''() => document.getAnimations().every(animation =>
        animation.effect.getComputedTiming().iterations === Infinity ||
        animation.playState === 'finished' || animation.playState === 'idle')''')
    page.screenshot(path=path, full_page=True)


@pytest.mark.parametrize('format,area,ready', [
    ('mixes', 'directions', '.gen-card-body[data-tracks]'),
    ('albums', 'album-choices', '.album-choice[aria-labelledby]'),
])
@pytest.mark.parametrize('leave', [False, True])
def test_home_shell_shows_skeleton_before_selected_fragment(
        store, home_pages_only, page, request, format, area, ready, leave):
    from tests.onboarding_support import publish_live_mix_inputs

    if format == 'mixes':
        publish_live_mix_inputs(store, now=1)
    else:
        publish_personal_album(store, now=1, count=2)
    returning_listener(store, format, now=1)
    store.settings.set_setting('home_format', format)
    base = request.getfixturevalue('live_app')
    pending, errors = [], []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.route('https://**', lambda route: route.abort())
    page.route('**/*fragment=1', lambda route: pending.append(route))
    page.set_viewport_size({'width': 1440, 'height': 1000})
    with page.expect_request(lambda request: f'panel={area}&fragment=1' in request.url):
        response = page.goto(base + '/')
    assert response.ok
    panel = page.locator(f'[data-dash="{area}"]')
    skeleton = panel.locator('[data-home-skeleton]')
    expect(skeleton).to_be_visible()
    expect(panel.locator('[aria-busy="true"]')).to_be_visible()
    expect(page.get_by_role('tab', name='Mix tapes' if format == 'mixes' else 'Long play', exact=True)).to_be_visible()
    assert len(pending) == 1
    assert f'panel={area}&fragment=1' in pending[0].request.url
    assert panel.locator(ready).count() == 0
    assert 'data-home-skeleton' in response.text()
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    _settled_capture(page, output / f'home-skeleton-{format}-{leave}.png')
    if leave:
        with page.expect_event('requestfailed', predicate=lambda event: event.url == pending[0].request.url):
            page.get_by_role('link', name='Charts', exact=True).click()
        expect(page.get_by_role('heading', name='Charts', exact=True)).to_be_visible()
        expect(page.locator('[data-home-skeleton]')).to_have_count(0)
    else:
        pending[0].continue_()
        expect(skeleton).to_have_count(0)
        expect(panel.locator(ready).first).to_be_visible()
        expect(panel.locator('[aria-busy="true"]')).to_have_count(0)
        _settled_capture(page, output / f'home-ready-{format}.png')
    assert not errors


@pytest.mark.parametrize('onboarding', [False, True])
def test_pending_import_respects_home_choice_and_onboarding(
        store, home_pages_only, page, request, onboarding):
    account = store.accounts.upsert_account('main', None, True)
    previous = {'status': 'interrupted', 'account_id': account, 'source': {'playlists': [], 'albums': []}}
    save_job(store, previous)
    store.settings.set_setting('onboard_welcome_dismissed', '1')
    if not onboarding:
        returning_listener(store, 'albums')
        publish_personal_album(store, now=1, count=2)
        store.settings.set_setting('home_format', 'albums')
    base = request.getfixturevalue('live_app')
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.route('https://**', lambda route: route.abort())
    page.set_viewport_size({'width': 1440, 'height': 1000})
    response = page.goto(base + '/')
    assert response.ok
    panel = 'unlocks' if onboarding else 'album-choices'
    expect(page.locator('#home')).to_have_attribute('data-home-panel', panel)
    if onboarding:
        roadmap = page.get_by_role('region', name='Festival roadmap')
        expect(roadmap).to_be_visible()
        assert roadmap.locator('[data-landmark]').count() > 0
        expect(page.get_by_role('tab', name='Needs attention')).to_have_count(0)
        expect(page.locator('#spotify-library-notice')).to_be_visible()
        page.screenshot(path=output / 'pending-import-onboarding.png', full_page=True)
        page.reload()
        expect(page.locator('#home')).to_have_attribute('data-home-panel', 'unlocks')
        expect(roadmap).to_be_visible()
    else:
        home = page.get_by_role('tab', name='Long play')
        attention = page.get_by_role('tab', name='Needs attention')
        expect(home).to_have_attribute('aria-selected', 'true')
        expect(attention).to_have_attribute('aria-selected', 'false')
        expect(page.get_by_role('heading', name='Your next record')).to_be_visible()
        expect(page.locator('#spotify-library-notice')).to_have_count(0)
        expect(page.locator('[data-dash=album-choices]')).to_have_css('opacity', '1')
        page.evaluate('''async () => {
            await document.fonts.ready;
            await Promise.all(document.getAnimations().filter(animation =>
                Number.isFinite(animation.effect.getComputedTiming().endTime)
            ).map(animation => animation.finished.catch(() => {})));
            await new Promise(requestAnimationFrame);
        }''')
        page.screenshot(path=output / 'pending-import-chosen-home.png', full_page=True)
        page.reload()
        expect(home).to_have_attribute('aria-selected', 'true')
        with page.expect_response('**/?panel=notices&fragment=1') as notice:
            attention.click()
        assert notice.value.ok
        expect(attention).to_have_attribute('aria-selected', 'true')
        expect(home).to_have_attribute('aria-selected', 'false')
        expect(page.get_by_role('link', name='Retry import')).to_have_attribute(
            'href', '/setup?tab=import&source=spotify-library')
        expect(page.locator('[data-dash=notices]')).to_have_css('opacity', '1')
        page.screenshot(path=output / 'pending-import-deliberate-attention.png', full_page=True)
        # An explicit hash remains a destination; an ordinary new Home visit
        # still follows the saved choice even after looking at attention items.
        page.reload()
        expect(attention).to_have_attribute('aria-selected', 'true')
        page.goto(base + '/')
        expect(home).to_have_attribute('aria-selected', 'true')
        assert store.settings.get_setting('home_format') == 'albums'
    assert load_job(store) == previous
    assert errors == []


def test_mix_scaffold_replaces_in_place_without_blank_refresh(store, home_pages_only, page, request):
    import base64
    from tests.onboarding_support import publish_live_mix_inputs

    publish_live_mix_inputs(store, now=1)
    returning_listener(store, 'mixes', now=1)
    store.settings.set_setting('home_format', 'mixes')
    base = request.getfixturevalue('live_app')
    pending_fragment, pending_images, errors = [], [], []
    pixel_png = base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
    )
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.route('https://i.ytimg.com/**', lambda route: pending_images.append(route))
    page.route('**/*fragment=1', lambda route: pending_fragment.append(route))
    page.set_viewport_size({'width': 1440, 'height': 1000})
    with page.expect_request(lambda req: 'panel=directions&fragment=1' in req.url):
        response = page.goto(base + '/')
    assert response.ok
    panel = page.locator('[data-dash="directions"]')
    expect(panel.locator('[data-home-skeleton]')).to_be_visible()
    assert len(pending_fragment) == 1

    # Wait for the initial panel entrance (dash-in) to settle, then capture scaffold card
    # geometry and the 16 per-tile scaffold hues before swap.
    page.wait_for_function('''() => document.getAnimations().every(animation =>
        animation.effect.getComputedTiming().iterations === Infinity ||
        animation.playState === 'finished' || animation.playState === 'idle')''')
    before = page.evaluate('''() => {
        const cards = [...document.querySelectorAll('[data-dash="directions"] [data-home-skeleton] .gen-card')];
        return {
            rects: cards.map(c => {
                const r = c.getBoundingClientRect();
                return [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)];
            }),
            hues: [...document.querySelectorAll('[data-dash="directions"] .home-skeleton-swatch')]
                .map(el => el.style.getPropertyValue('--scaffold-h').trim()),
        };
    }''')
    assert len(before['rects']) == 4 and len(before['hues']) == 16

    # Release the directions fragment while holding artwork requests so we can verify
    # in-place replacement (zero blank opacity-0 flash, preserved scaffold swatches, exact geometry).
    pending_fragment[0].continue_()
    expect(panel.locator('#home-mode-cards[data-scaffold-replaced="1"]')).to_be_visible()
    expect(panel.locator('[data-home-skeleton]')).to_have_count(0)

    mid = page.evaluate('''() => {
        const board = document.querySelector('#home-mode-cards');
        const cards = [...board.querySelectorAll(':scope > .gen-card')];
        const mark = board.querySelector('.mix-opening-mark');
        const cells = [...board.querySelectorAll('.gen-poster-cell.has-scaffold-backdrop')];
        return {
            rects: cards.map(c => {
                const r = c.getBoundingClientRect();
                return [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)];
            }),
            opacities: cards.map(c => getComputedStyle(c).opacity),
            animations: cards.map(c => getComputedStyle(c).animationName),
            markDisplay: mark ? getComputedStyle(mark).display : 'none',
            backdropCount: cells.length,
            firstHue: cells[0]?.style.getPropertyValue('--scaffold-h').trim() || '',
        };
    }''')
    assert mid['rects'] == before['rects'], f'Card geometry shifted on swap: {before["rects"]} -> {mid["rects"]}'
    assert mid['opacities'] == ['1', '1', '1', '1']
    assert mid['animations'] == ['none', 'none', 'none', 'none']
    assert mid['markDisplay'] == 'none'
    assert mid['backdropCount'] > 0
    assert mid['firstHue'] == before['hues'][0]

    # Once artwork arrives, covers reveal in place and clear scaffold backdrops cleanly.
    for route in pending_images:
        route.fulfill(status=200, content_type='image/png', body=pixel_png)
    expect(panel.locator('.gen-poster-cell.has-scaffold-backdrop')).to_have_count(0, timeout=3000)
    assert panel.locator('#home-mode-cards .gen-poster-cell img').first.evaluate(
        'img => getComputedStyle(img).opacity') == '1'
    assert errors == []
