"""Explicit read-only review of the installed, normally selected listening story."""
from datetime import datetime, timezone
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect


@pytest.mark.browser
def test_installed_charts_normally_publishes_corrected_slow_heart(page, request):
    facts = json.loads(Path('/tmp/tuneconsole-root-review-2037-current-facts-20261205.json').read_text())
    story = facts['selected_story']
    output = Path(request.config.getoption('output'))
    observed = {'observed_utc': datetime.now(timezone.utc).isoformat(),
                'entry_point': 'Installed Playlists > visible Charts > default Home edition',
                'allowed_methods': ['GET', 'HEAD'], 'native_actions': [],
                'blocked_requests': [], 'page_errors': []}

    def read_only(route):
        if route.request.method in ('GET', 'HEAD'):
            route.continue_()
        else:
            observed['blocked_requests'].append({'method': route.request.method, 'url': route.request.url})
            route.abort()

    page.route('**/*', read_only)
    page.on('pageerror', lambda error: observed['page_errors'].append(str(error)))
    page.set_viewport_size({'width': 1600, 'height': 1100})
    page.goto('http://127.0.0.1:8765/playlists', timeout=45000)
    expect(page.get_by_role('link', name='Charts', exact=True)).to_be_visible()
    page.get_by_role('link', name='Charts', exact=True).click(timeout=45000)
    panel = page.locator('.le-story').filter(has=page.get_by_role('heading', name=story['title'], exact=True))
    expect(panel).to_be_visible(timeout=45000)
    expect(page.locator('#app-page')).to_have_css('opacity', '1')
    page.evaluate('document.fonts.ready')
    page.screenshot(path=str(output / 'installed-charts-full-1600.png'), full_page=True)
    panel.screenshot(path=str(output / 'installed-slow-heart-card-1600.png'))
    observed.update(url=page.url, story=panel.inner_text(),
                    asset_version=page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                    chromium=page.context.browser.version,
                    play_marks=panel.locator('[data-listening-day]').evaluate_all(
                        'marks => marks.map(mark => ({day: mark.dataset.listeningDay, x: mark.getAttribute("cx")}))'),
                    heart_marks=panel.locator('[data-decision-day]').evaluate_all(
                        'marks => marks.map(mark => mark.dataset.decisionDay)'),
                    date_labels=panel.locator('.le-svg-date').all_inner_texts())
    (output / 'installed-slow-heart-observation.json').write_text(json.dumps(observed, indent=2) + '\n')
    expect(panel.locator('.le-evidence')).to_have_text(story['evidence'])
    counts = facts['cases']['selected']['plays']
    assert sorted(mark['day'] for mark in observed['play_marks']) == sorted(counts)
    assert observed['heart_marks'] == [story['decision_day']]
    begin = datetime.fromisoformat(min(counts))
    heart = datetime.fromisoformat(story['decision_day'])
    span = (heart - begin).days + 1
    for mark in observed['play_marks']:
        elapsed = (datetime.fromisoformat(mark['day']) - begin).days
        assert abs(float(mark['x']) - (60 + 600 * (elapsed + .5) / span)) < .000001
    first = panel.locator(f'[data-listening-day="{min(counts)}"]')
    first.focus()
    expect(page.get_by_role('tooltip')).to_have_text(
        f'{begin:%b} {begin.day}, {begin:%Y}: {counts[min(counts)]} plays')
    panel.locator('[data-decision-day]').focus()
    expect(page.get_by_role('tooltip')).to_have_text(f'{heart:%b} {heart.day}, {heart:%Y}: Heart')
    panel.locator('[data-decision-day]').evaluate('node => node.blur()')
    page.mouse.move(0, 0)
    assert not observed['page_errors']
