"""Observe ordinary Home story discovery on an isolated actual library."""
import json
from socket import socket
import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from tests.home_fixture_support import returning_listener
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import into_recently
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_actual_home_story_discovery_and_song_destination(page, monkeypatch):
    report = {'entry': 'Home, visible Into recently tab, story song link',
              'limits': 'Private actual-library copy; no audio playback'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    store = Store.open_current(path)
    try:
        now = report['managed_library']['created_at'] + 1
        returning_listener(store, 'vibes', now=now)
        report['controlled_setup'] = 'Completed setup and prior Vibe use; no real-library progression claim'
        monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
        app = create_app(store, dict, now_fn=lambda: now, background_work=False)
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            base = f'http://127.0.0.1:{sock.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                fetched = []

                def fetch(kind, display, **kwargs):
                    fetched.append({'kind': kind, 'display': display})
                    return {'title': display,
                            'extract': f'{display} is the subject of this controlled story review. '
                                       'The saved Library supplies the related songs shown below.',
                            'url': 'https://en.wikipedia.org/wiki/' + display.replace(' ', '_'),
                            'thumbnail': None}

                deadline = time.monotonic() + 180
                while True:
                    pending = app.state.ctx.work.start_worker(
                        lambda: into_recently.prepare(store, now, fetch_fn=fetch)).result(90)
                    if not pending:
                        break
                    assert time.monotonic() < deadline, 'Private story preparation did not finish'
                report['controlled_provider_responses'] = fetched
                report['prepared_cards'] = into_recently.load(store, now)[0]
                page.set_viewport_size({'width': 1440, 'height': 1000})
                response = page.goto(base + '/', timeout=90000)
                assert response.ok
                tab = page.get_by_role('tab', name='Into recently', exact=True)
                expect(tab).to_be_visible(timeout=30000)
                page.screenshot(path=report_file('story-review-home-before-tab.png'), full_page=True)
                tab.click()
                expect(tab).to_have_attribute('aria-selected', 'true', timeout=30000)
                panel = page.locator('[data-dash="recent"]')
                expect(panel.locator('.into-card').first).to_be_visible(timeout=30000)
                report['story_count'] = panel.locator('.into-card').count()
                report['listener_text'] = panel.inner_text()
                report['subjects'] = panel.locator('.into-card').evaluate_all(
                    'cards => cards.map(card => ({subject: card.dataset.subject, text: card.innerText}))')
                for width, height in ((1440, 1000), (1920, 1080)):
                    page.set_viewport_size({'width': width, 'height': height})
                    page.screenshot(path=report_file(f'story-review-{width}.png'), full_page=True)
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                song = panel.locator('.into-song-title').first
                expect(song).to_be_visible()
                report['song'] = {'title': song.inner_text(), 'href': song.get_attribute('href')}
                song.click()
                expect(page).to_have_url(base + report['song']['href'], timeout=30000)
                expect(page.get_by_role('heading', name=report['song']['title'], exact=True).first).to_be_visible(timeout=30000)
                report['song_destination'] = page.url
                page.screenshot(path=report_file('story-review-song-destination.png'), full_page=True)
    finally:
        store.conn.close()
        report_file('/tmp/tuneconsole-root-review-story-render.json').write_text(
            json.dumps(report, indent=2, default=str) + '\n')
