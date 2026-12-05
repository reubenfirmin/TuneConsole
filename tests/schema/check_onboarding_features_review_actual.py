"""Reach affected music features from ordinary Home on a private owner snapshot."""
from contextlib import closing
import json
from time import perf_counter

import pytest
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.schema.check_onboarding_retirement_review_actual import application
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import home_vibe

pytestmark = pytest.mark.browser


def test_owner_opens_each_music_feature_and_changes_vibe(page, monkeypatch):
    report = {'screens': [], 'http': []}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.on('response', lambda response: report['http'].append({
        'url': response.url, 'status': response.status})
        if '/home/' in response.url or 'fragment=1' in response.url else None)

    def capture(name):
        page.mouse.move(1400, 20)
        page.evaluate('''async () => {
            await document.fonts.ready;
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        }''')
        page.wait_for_function('''() => document.getAnimations().every(animation =>
            animation.effect.getComputedTiming().iterations === Infinity ||
            animation.playState === 'finished' || animation.playState === 'idle')''')
        page.screenshot(path=str(report_file(name + '.png')), full_page=True)
        assert page.locator('body').evaluate('body => body.scrollWidth <= innerWidth')

    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        completion = store.onboarding_progress.read()['complete_at']
        assert completion is not None
        with application(store) as url:
            started = perf_counter()
            page.goto(url)
            expect(page.locator('.home-dashboard')).to_be_visible(timeout=60000)
            report['home_seconds'] = perf_counter() - started
            for label, area, selector in (
                    ('Mix tapes', 'directions', '.gen-card-body[data-tracks]'),
                    ('Long play', 'album-choices', '.album-choice'),
                    ('Discover', 'discover', '#discovery-track-grid > *'),
                    ('Revisit', 'rediscover', '.redis-song'),
                    ('Into recently', 'recent', '.into-card')):
                tab = page.get_by_role('tab', name=label, exact=True)
                expect(tab).to_be_visible()
                started = perf_counter()
                tab.click()
                expect(tab).to_have_attribute('aria-selected', 'true', timeout=60000)
                panel = page.locator(f'[data-dash="{area}"]')
                expect(panel.locator(selector).first).to_be_visible(timeout=60000)
                report['screens'].append({'label': label, 'seconds': perf_counter() - started,
                    'items': panel.locator(selector).count(), 'text': panel.inner_text(),
                    'links': panel.locator('a[href]').evaluate_all(
                        'links => links.map(link => ({text: link.textContent, href: link.getAttribute("href")}))')})
                capture('feature-' + area)
                report_file('feature-navigation.json').write_text(json.dumps(report, indent=2) + '\n')

            page.get_by_role('tab', name='Mix tapes', exact=True).click()
            cards = page.locator('#home-mode-cards .gen-card-body[data-tracks]')
            expect(cards).to_have_count(4)
            report['before_vibe'] = cards.evaluate_all('cards => cards.map(card => JSON.parse(card.dataset.tracks))')
            launcher = page.get_by_role('button', name='Tune these mixes', exact=True)
            expect(launcher).to_be_visible()
            launcher.click()
            dialog = page.get_by_role('dialog', name='Tune these mixes', exact=True)
            expect(dialog).to_be_visible()
            dialog.get_by_role('tab', name='Vibe', exact=True).click()
            expect(dialog.get_by_role('radio', name='Relax', exact=True)).to_be_visible()
            capture('feature-vibe-controls')
            started = perf_counter()
            with page.expect_response('**/home/vibe', timeout=60000) as changed:
                dialog.get_by_role('radio', name='Relax', exact=True).check()
            assert changed.value.ok
            expect(dialog).to_be_hidden()
            expect(cards).to_have_count(4)
            report['vibe_seconds'] = perf_counter() - started
            report['after_vibe'] = cards.evaluate_all('cards => cards.map(card => JSON.parse(card.dataset.tracks))')
            assert all(len(tracks) >= 4 for tracks in report['after_vibe'])
            assert report['after_vibe'] != report['before_vibe']
            assert store.settings.get_setting(home_vibe.SETTING) == 'relax'
            assert store.onboarding_progress.read()['complete_at'] == completion
            capture('feature-relaxed-mixes')
            report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
            report['browser'] = page.context.browser.version
    report_file('feature-navigation.json').write_text(json.dumps(report, indent=2) + '\n')
