"""Compare the interactive Taste matrix on one managed Library generation."""
from contextlib import closing
import hashlib
import json

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.liked_heatmap_support import position_card_below_header
from tests.live_server import LiveServer
from yt_playlist.composition import updatecheck
from yt_playlist.composition.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_actual_taste_matrix(page, monkeypatch):
    report = {}
    database = managed_database(report=report)
    if database is None:
        pytest.skip('Requires a managed library')
    # The managed image mounts the source tree without installed package metadata.
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(database)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, lambda: {}, now_fn=lambda: report['managed_library']['created_at'],
                         background_work=False)
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=0, log_level='warning'))
        with LiveServer(server):
            port = server.servers[0].sockets[0].getsockname()[1]
            page.set_viewport_size({'width': 1440, 'height': 1080})
            page.route('https://**', lambda route: route.abort())
            page.goto(f'http://127.0.0.1:{port}/taste#profile', timeout=90000)
            canvas = page.locator('.taste-liked-heatmap-canvas')
            expect(canvas).to_be_visible(timeout=60000)
            expect(canvas).to_have_attribute('data-layout-ready', 'true')
            card = page.locator('.taste-liked-map')
            page.evaluate('document.fonts.ready')
            position_card_below_header(card)
            data = card.locator('[data-taste-liked-heatmap]').text_content()
            graph = json.loads(data)
            count = int(canvas.get_attribute('data-group-count'))
            assert count > 4
            result = dict(baseline=report['managed_library']['id'], groups=count, edges=len(graph['edges']),
                          graph=hashlib.sha256(data.encode()).hexdigest())
            report_file('matrix.png').write_bytes(card.screenshot(animations='disabled'))
            card.get_by_role('button', name='Zoom in', exact=True).click()
            assert float(canvas.get_attribute('data-visible-groups')) == count / 2
            box = canvas.bounding_box()
            x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
            page.mouse.move(x, y)
            page.mouse.down()
            start = float(canvas.get_attribute('data-first-col'))
            page.mouse.move(x + (60 if start > 0 else -60), y, steps=8)
            page.mouse.up()
            expect(canvas).to_be_focused()
            canvas.evaluate('() => new Promise(resolve => requestAnimationFrame(resolve))')
            assert float(canvas.get_attribute('data-first-col')) != start
            label = canvas.get_attribute('aria-label')
            canvas.press('ArrowRight')
            expect(canvas).not_to_have_attribute('aria-label', label)
            report_file('zoomed.png').write_bytes(card.screenshot(animations='disabled'))
            result['frame_ms'] = canvas.evaluate('''async el => {
                const durations = [];
                for (let i = 0; i < 20; i++) {
                    const t = performance.now();
                    el.dispatchEvent(new KeyboardEvent('keydown', {key:i % 2 ? 'ArrowRight' : 'ArrowLeft'}));
                    await new Promise(requestAnimationFrame);
                    durations.push(performance.now() - t);
                }
                return durations;
            }''')
            card.get_by_role('button', name='Show all').click()
            expect(canvas).to_have_attribute('data-visible-groups', str(count))
            report_file('matrix.json').write_text(json.dumps(result))
            print(result)
