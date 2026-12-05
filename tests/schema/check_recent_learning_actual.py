"""Inspect Recent & Learning against a private copy of the installed library."""
import json
import socket
from contextlib import closing

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_actual_library_recent_learning_page(page, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        latest_play_at = store.conn.execute('SELECT MAX(played_at) FROM play_events').fetchone()[0]
        assert latest_play_at is not None
        app = create_app(store, lambda: {}, now_fn=lambda: latest_play_at + 1,
                         background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.route('https://**', lambda route: route.abort())
                page.set_viewport_size({'width': 1440, 'height': 1000})
                response = page.goto(f'http://127.0.0.1:{port}/taste#learning', timeout=90000)
                assert response.ok
                expect(page.locator('.learning-progress-cards .learning-card')).to_have_count(3, timeout=90000)
                expect(page.locator('#listening-comparison-status')).to_be_empty(timeout=30000)
                expect(page.locator('.listening-changes')).to_have_count(1)
                expect(page.locator('.listening-window .listening-effects')).to_have_count(0)
                now_songs = page.locator('.listening-window').first.locator('.listening-heard strong').all_text_contents()
                today_songs = page.locator('.listening-window').last.locator('.listening-heard strong').all_text_contents()
                assert not set(now_songs).intersection(today_songs)
                expect(page.locator('.learning-source')).to_have_count(4)
                assert page.locator('.learning-source svg.learning-trend').count() == 4
                sound = page.locator('#taste-recent-sound')
                sound.scroll_into_view_if_needed()
                expect(sound).not_to_contain_text('Loading recent sound', timeout=30000)
                expect(sound.locator('.sound-chart')).to_be_visible()
                expect(sound.locator('.sound-axis')).to_contain_text('shared scale')
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.locator('#listening-comparison').screenshot(
                        path=report_file(f'listening-actual-{width}.png'))
                    sound.screenshot(path=report_file(f'recent-sound-actual-{width}.png'))
                page.set_viewport_size({'width': 1440, 'height': 1000})
                first_sound = sound.locator('.sound-row[data-tip]').first
                first_sound.focus()
                expect(page.locator('.viz-tip.on')).to_contain_text('The chart zooms to the labelled range')
                page.screenshot(path=report_file('recent-sound-actual-focus.png'))
                first_sound.blur()
                report_file('listening-layout.json').write_text(json.dumps({
                    'listens': page.locator('.listening-count').all_inner_texts(),
                    'now_preview': now_songs, 'today_preview': today_songs,
                    'effects': page.locator('.listening-effects').all_inner_texts(),
                    'sound': sound.inner_text(),
                    'sound_data': sound.locator('[data-tip]').evaluate_all(
                        '(items) => items.map(item => JSON.parse(item.dataset.tip))'),
                }, indent=2))
                log = page.locator('.learning-event-log').first
                log.locator('summary').first.click()
                expect(log.locator('.learning-events > details').first).to_be_visible()
                print('RECENT_LEARNING_ARTISTS=' + page.locator('.learning-card--artist').inner_text()[:500])
                print('RECENT_LEARNING_SOURCES=' + ' | '.join(page.locator('.learning-source').all_inner_texts())[:500])
                for cards in page.locator('.learning-progress-cards, .learning-other .learning-cards').all():
                    tops = cards.locator(':scope > .learning-card').evaluate_all(
                        '(items) => items.map(item => item.getBoundingClientRect().top)'
                    )
                    assert len(tops) == 3 and max(tops) - min(tops) < 1
                page.screenshot(path=report_file('recent-learning-actual-1440.png'), full_page=True)
                first = page.locator('.learning-card--artist .learning-entry').first
                if first.count():
                    first.hover()
                    page.screenshot(path=report_file('recent-learning-actual-hover.png'))
                faithless = page.locator('.learning-card--artist .learning-entry').filter(has_text='Faithless')
                if faithless.count():
                    faithless.click()
                    expect(page.locator('.learning-card--artist .learning-meter-copy')).to_contain_text('Last activity')
                    faithless.hover()
                    expect(faithless.locator('.learning-entry-tooltip')).to_contain_text(
                        'Recommendations currently favor more of this music')
                    page.screenshot(path=report_file('recent-learning-faithless-hover.png'))
                page.set_viewport_size({'width': 1024, 'height': 900})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                for cards in page.locator('.learning-progress-cards, .learning-other .learning-cards').all():
                    tops = cards.locator(':scope > .learning-card').evaluate_all(
                        '(items) => items.map(item => item.getBoundingClientRect().top)'
                    )
                    assert len(tops) == 3 and max(tops) - min(tops) < 1
                page.screenshot(path=report_file('recent-learning-actual-1024.png'), full_page=True)
                assert errors == []
