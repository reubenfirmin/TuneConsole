"""Review ordinary Mix Tape Play placement on a private actual-library page."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import platform
import socket

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_mix_play_reveals_on_actual_library(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    static = Path('src/yt_playlist/web/static')
    artwork = sorted((static / 'vibes').glob('*.webp'))
    assert artwork

    def external(route):
        if route.request.resource_type == 'image':
            route.fulfill(content_type='image/webp',
                          path=artwork[sum(route.request.url.encode()) % len(artwork)])
        else:
            route.abort()

    page.route('https://**', external)
    report = {
        'data': 'Actual saved Mix Tape cards; any external image requests use controlled artwork; loaded images are recorded separately',
        'entry_point': 'Home > visible Mix tapes tab > hover and keyboard Play',
        'python': platform.python_version(),
        'chromium': page.context.browser.version,
        'assets': {},
        'poster_images': [],
        'reveals': [],
    }
    def observe(play, width, card, state):
        expect(play).to_have_css('opacity', '1')
        expect(play.locator('svg, .gen-play-art')).to_have_count(0)
        result = play.evaluate('''button => {
            const artwork = button.closest('.gen-card').querySelector('.gen-poster').getBoundingClientRect();
            const box = button.getBoundingClientRect();
            const x = artwork.x + artwork.width / 2, y = artwork.y + artwork.height / 2;
            const target = document.elementFromPoint(x, y);
            return {dx: box.x + box.width / 2 - x, dy: box.y + box.height / 2 - y,
                clickable: target === button || button.contains(target),
                text: button.textContent.trim(),
                artwork: {width: artwork.width, height: artwork.height},
                button: {width: box.width, height: box.height}};
        }''')
        assert abs(result['dx']) <= .5 and abs(result['dy']) <= .5
        assert result['clickable']
        assert 'Play mix' in result['text']
        report['reveals'].append({'width': width, 'card': card, 'state': state,
                                  **result})

    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, dict, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            base = f'http://127.0.0.1:{port}'
            server = uvicorn.Server(uvicorn.Config(app, port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                for width, height in ((1440, 1000), (1920, 1080)):
                    page.set_viewport_size({'width': width, 'height': height})
                    assert page.goto(base + '/', timeout=90000).ok
                    tab = page.get_by_role('tab', name='Mix tapes', exact=True)
                    expect(tab).to_be_visible(timeout=30000)
                    tab.click()
                    cards = page.locator('#home-mode-cards > .gen-card:has(.gen-play)')
                    expect(cards).to_have_count(4, timeout=30000)
                    page.evaluate('''() => Promise.all(document.getAnimations().filter(
                        animation => Number.isFinite(animation.effect.getTiming().iterations)
                    ).map(animation => animation.finished.catch(() => {})))''')
                    report['poster_images'].append({'width': width, 'images': cards.locator(
                        '.gen-poster img').evaluate_all('''images => images.map(img => ({
                            src: img.currentSrc || img.src, complete: img.complete,
                            width: img.naturalWidth
                        }))''')})
                    for index in range(4):
                        card = cards.nth(index)
                        play = card.get_by_role('button', name='Save and play this mix', exact=True)
                        tab.focus()
                        for reveal in range(2):
                            page.mouse.move(0, 0)
                            expect(play).to_have_css('opacity', '0')
                            card.locator('.gen-poster-cell').first.hover()
                            observe(play, width, card.get_attribute('id'), f'hover-{reveal}')
                            card.locator('.gen-concept').hover()
                            expect(play).to_have_css('opacity', '1')
                            if index == 0:
                                page.screenshot(path=report_file(f'mix-reveal-{width}-{reveal}.png'), full_page=True)
                        page.mouse.move(0, 0)
                        expect(play).to_have_css('opacity', '0')
                        card.locator('.gen-poster').focus()
                        observe(play, width, card.get_attribute('id'), 'keyboard')
                        page.keyboard.press('Tab')
                        expect(play).to_be_focused()
                        expect(play).to_have_css('opacity', '1')
                    page.screenshot(path=report_file(f'mix-keyboard-{width}.png'), full_page=True)
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                for name in ('home-board.js', 'app-styles.css'):
                    response = page.request.get(base + '/static/' + name)
                    assert response.status == 200
                    digest = hashlib.sha256(response.body()).hexdigest()
                    assert digest == hashlib.sha256((static / name).read_bytes()).hexdigest()
                    report['assets'][name] = digest
                assert not errors
                report_file('mix-play-review.json').write_text(json.dumps(report, indent=2))
