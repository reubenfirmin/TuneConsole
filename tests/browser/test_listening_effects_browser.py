"""Inspect listening and measured effects together, without controlling the player."""
import time
from pathlib import Path

import numpy as np
import pytest
from playwright.sync_api import expect

from tests.test_listening_effects import _listening


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('automatic_timeout', [False, True], ids=['immediate', 'after-timeout'])
def test_listening_cards_keep_the_music_visible_while_comparing_and_retry_quietly(
        store, page, request, monkeypatch, automatic_timeout):
    from yt_playlist.web import app as webapp

    now, _ = _listening(store, grouped=True)
    create = webapp.create_app

    def with_clock(*args, **kwargs):
        return create(*args, **{**kwargs, 'now_fn': lambda: now})

    monkeypatch.setattr(webapp, 'create_app', with_clock)
    live_app = request.getfixturevalue('live_app')
    errors, comparisons, panel_requests = [], [], []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('request', lambda req: panel_requests.append(req.url)
            if '/taste/panels/learning' in req.url else None)
    endpoint = '**/taste/viz/listening-effects'
    page.route(endpoint, lambda route: comparisons.append(route))
    page.clock.install()
    page.set_viewport_size({'width': 1440, 'height': 1100})
    page.goto(live_app + '/taste#learning')
    cards = page.locator('.listening-window')
    expect(cards).to_have_count(2)
    current = page.get_by_role('article', name='Now', exact=True)
    expect(current.locator('.listening-count')).to_contain_text('3')
    expect(current.locator('.listening-heard li')).to_have_count(3)
    expect(page.locator('.listening-comparison-pending')).to_be_visible()
    details = current.locator('.listening-use-details')
    details.locator('summary').focus()
    details.locator('summary').press('Enter')
    expect(details).to_have_attribute('open', '')
    expect(details).to_contain_text('Song 0')
    expect(details).to_contain_text('Used to choose the music for mixes.')
    assert len(comparisons) == 1
    # Control the automatic retry timer independently of the manual click.
    page.clock.pause_at(time.time() + 60)
    comparisons[0].abort()
    retry = page.get_by_role('button', name='Show recommendation changes', exact=True)
    expect(retry).to_be_visible()
    if automatic_timeout:
        # Shorten only the automatic request's real XHR timeout.
        page.locator('#listening-comparison').evaluate('''panel =>
            panel.addEventListener('htmx:configRequest', event => { event.detail.timeout = 300 }, {once: true})''')
        with page.expect_request(endpoint):
            page.clock.run_for(2100)
        expect(retry).to_be_visible()
        assert len(comparisons) == 2
    expect(page.locator('.listening-comparison-pending')).to_be_hidden()
    expect(current.locator('.listening-count')).to_contain_text('3')
    before_click = len(comparisons)
    with page.expect_request(endpoint) as manual:
        retry.click()
    page.clock.resume()
    page.wait_for_function('document.querySelector("#listening-comparison").dataset.failed === "false"')
    expect(retry).to_be_hidden()
    expect(page.locator('#listening-comparison')).to_have_class('listening-comparison htmx-request')
    assert len(comparisons) == before_click + 1
    assert comparisons[-1].request == manual.value
    with page.expect_response(endpoint) as comparison:
        comparisons[-1].continue_()
    assert comparison.value.status == 200, comparison.value.text()
    changes = page.get_by_role('article', name='Recommendation changes', exact=True)
    expect(changes.get_by_role('heading', name='Now', exact=True)).to_be_visible()
    expect(changes.locator('.listening-bar--after')).to_have_count(2)
    assert len(comparisons) == before_click + 1
    expect(changes.locator('#listening-today-comparison')).to_contain_text('Now takes priority for mixes')
    expect(current.locator('.listening-effects')).to_have_count(0)
    expect(page.get_by_role('article', name='Today', exact=True)).to_contain_text("Today's songs are also in Now.")
    expect(details).to_have_attribute('open', '')
    assert len(panel_requests) == 1
    expect(page.locator('#listening-comparison-status')).to_be_empty()
    expect(changes.locator('.listening-song-moves li').first).to_be_visible()
    expect(current).not_to_contain_text('eligible')
    expect(current).not_to_contain_text('music groups')
    expect(page.locator('.listening-heard img')).to_have_count(3)
    page.wait_for_function('''Array.from(document.querySelectorAll('.listening-heard img'))
        .every(img => img.complete && img.naturalWidth > 0)''')
    details.locator('summary').press('Enter')
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 1100})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        boxes = page.locator('.listening-song-art:visible').evaluate_all(
            '(items) => items.map(item => [item.clientWidth, item.clientHeight])')
        assert boxes and all(width == pytest.approx(height, abs=1) and 30 <= width <= 50
                             for width, height in boxes)
        suffix = '-after-timeout' if automatic_timeout else ''
        page.locator('#listening-comparison').screenshot(path=str(output / f'listening-effects{suffix}-{width}.png'))
    assert errors == []


def test_today_preview_shows_other_songs_but_keeps_all_listens_and_details(store, page, request, monkeypatch):
    from yt_playlist.web import app as webapp

    now, keys = _listening(store, grouped=False)
    account = store.accounts.get_accounts()[0].id
    for index in (3, 4):
        store.history.record_play_event(account, keys[index], f'song-{index}', now - 7200 + index,
                                        source_timezone='UTC')
    # Return to a different song, rather than reporting the still-playing last
    # song again (which correctly reconciles to the same listen).
    store.history.record_play_event(account, keys[0], 'song-0', now - 5, source_timezone='UTC',
                                    browser_listen_id='returned-song')
    create = webapp.create_app
    monkeypatch.setattr(webapp, 'create_app', lambda *args, **kwargs:
                        create(*args, **{**kwargs, 'now_fn': lambda: now}))
    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/taste#learning')
    current = page.get_by_role('article', name='Now', exact=True)
    today = page.get_by_role('article', name='Today', exact=True)
    expect(current.locator('.listening-count strong')).to_have_text('4')
    expect(today.locator('.listening-count strong')).to_have_text('6')
    expect(current.locator('.listening-heard strong')).to_have_text(['Song 0', 'Song 2', 'Song 1'])
    expect(today.locator('.listening-heard strong')).to_have_text(['Song 4', 'Song 3'])
    expect(today).to_contain_text('Earlier today')
    expect(today).to_contain_text('All 5 songs in listening details')
    today.locator('.listening-use-details summary').click()
    expect(today.locator('.listening-use-details li')).to_have_count(5)
    expect(today.locator('.listening-use-details')).to_contain_text('Song 2')
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    today.locator('.listening-use-details summary').click()
    page.locator('.learning-windows').screenshot(path=str(output / 'distinct-listening-previews.png'))


@pytest.mark.parametrize('missing_today', [False, True])
def test_recent_sound_shows_small_signed_scores_on_one_scale_and_explains_them(
        store, page, request, monkeypatch, missing_today):
    from yt_playlist.controllers.taste_readings import TasteReadings
    from yt_playlist.rec.taste_display import centroid_tilt_panel

    # Controlled readings exercise the real renderer, geometry and tooltip.
    panel = centroid_tilt_panel(np.eye(2), {'dance': 0, 'jazz': 1},
        tilts={'session': None if missing_today else np.array([-.015, .003]),
               'transient': np.array([.003, 0.])},
        genres={'dance': 'Techno', 'jazz': 'Jazz'},
        genre_axes={'Techno': ('techno', None), 'Jazz': ('jazz', None)},
        family_labels={'techno': 'Techno', 'jazz': 'Jazz'},
        activity={'session': {'played': {'dance'}}, 'transient': {'liked': {'jazz'}}}, horizon_days=30)
    monkeypatch.setattr(TasteReadings, 'centroid_tilt_panel', lambda *args, **kwargs: panel)
    live_app = request.getfixturevalue('live_app')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(live_app + '/taste#learning')
    expect(page.locator('.listening-count strong')).to_have_text(['0', '0'])
    expect(page.locator('.listening-changes')).to_have_count(0)
    expect(page.locator('[hx-get="/taste/viz/listening-effects"]')).to_have_count(0)
    sound = page.locator('#taste-recent-sound')
    sound.scroll_into_view_if_needed()
    techno = sound.get_by_role('group', name='Techno', exact=True)
    jazz = sound.get_by_role('group', name='Jazz', exact=True)
    if missing_today:
        expect(techno.locator('.sound-reading--today')).to_contain_text('No comparison')
        expect(sound.locator('.sound-dot--today')).to_have_count(0)
        expect(jazz.locator('.sound-reading--recent strong')).to_have_text('+0')
        return
    expect(sound.locator('.sound-axis')).to_have_attribute('aria-label', 'Sound match score from -0.02 to 0.02')
    expect(techno.locator('.sound-reading strong')).to_have_text(['-0.015', '+0.003'])
    expect(jazz.locator('.sound-reading strong')).to_have_text(['+0.003', '+0'])
    assert techno.locator('.sound-dot--today').evaluate('(el) => parseFloat(el.style.left)') == pytest.approx(12.5)
    assert techno.locator('.sound-dot--recent').evaluate('(el) => el.style.left') == jazz.locator(
        '.sound-dot--today').evaluate('(el) => el.style.left')
    techno.hover()
    expect(page.locator('.viz-tip.on')).to_contain_text('Today score-0.015')
    expect(page.locator('.viz-tip.on')).to_contain_text('1 song played')
    page.mouse.move(0, 0)
    jazz.focus()
    expect(page.locator('.viz-tip.on')).to_contain_text('Recent score+0')
    expect(page.locator('.viz-tip.on')).to_contain_text('1 song liked')
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    jazz.blur()
    expect(page.locator('.viz-tip')).not_to_have_class('viz-tip on')
    for width in (1440, 1024):
        page.set_viewport_size({'width': width, 'height': 1000})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        sound.screenshot(path=str(output / f'recent-sound-signed-{width}.png'))

