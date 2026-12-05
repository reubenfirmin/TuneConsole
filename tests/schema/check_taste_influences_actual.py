"""Opt-in rendered Taste influences check using a private actual-library snapshot."""
from contextlib import closing
import json
from pathlib import Path
from socket import socket

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import taste_viz
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_actual_influences_explain_relative_weight(page, monkeypatch):
    database = managed_database()
    if database is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(database)
    with closing(store.conn):
        store.init_schema()
        panel = taste_viz.playlist_influence_panel(store)
        assert panel['show'], 'This acceptance dataset should contain unequal influences'
        assert all(row['weight'] > 1 / panel['active_total'] for row in panel['contexts'])
        assert panel['top_count'] == len(panel['contexts'])
        combined_share = sum(row['weight'] for row in panel['contexts']) * 100
        assert panel['top_share'] == f'{combined_share:.1f}'.rstrip('0').rstrip('.') + '%'
        evidence = {key: panel[key] for key in ('active_total', 'average_share',
                    'strongest_comparison', 'top_count', 'top_share')}
        evidence['rows'] = [{key: row[key] for key in ('title', 'percent_label', 'comparison')}
                            for row in panel['contexts']]
        evidence['other'] = panel['other']
        app = create_app(store, lambda: {}, background_work=False)
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port,
                                                    log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    page.goto(f'http://127.0.0.1:{port}/taste#profile', timeout=90000)
                    section = page.locator('#taste-playlist-influence')
                    section.scroll_into_view_if_needed()
                    expect(section.locator('.playlist-influence')).to_be_visible(timeout=90000)
                    stats = section.locator('.playlist-blend-stats')
                    expect(stats.locator('div', has=page.get_by_text('Contributing sources', exact=True))).to_have_text(
                        f"Contributing sources{panel['active_total']}")
                    expect(stats.locator('div', has=page.get_by_text('Equal share', exact=True))).to_have_text(
                        f"Equal share{panel['average_share']}")
                    summary = f"Top {panel['top_count']} {'influence' if panel['top_count'] == 1 else 'influences'}"
                    expect(stats.locator('div', has=page.get_by_text(summary, exact=True))).to_have_text(
                        summary + panel['top_share'])
                    expect(section.locator('.playlist-influence-intro, .playlist-blend-hint, .playlist-influence-footnote')).to_have_count(0)
                    expect(section).not_to_contain_text('Grey combines')
                    expect(section).not_to_contain_text('remaining shares are grouped')
                    rows = section.locator('.playlist-influence-row')
                    expect(rows).to_have_count(len(panel['segments']))
                    expect(rows.first.locator('.playlist-influence-comparison')).to_have_text(
                        panel['contexts'][0]['comparison'])
                    expect(section.locator('.scope-tag')).to_have_count(0)
                    expect(rows.first.locator('.playlist-influence-plays')).to_have_text(
                        f"{panel['contexts'][0]['source']['return_days']:,} listening days")
                    for index, context in enumerate(panel['contexts']):
                        if context.get('source', {}).get('kind') == 'album':
                            expect(rows.nth(index).locator('.playlist-influence-genres')).to_have_text('Album')
                            expect(rows.nth(index).locator('.playlist-influence-plays')).to_have_text(
                                f"{context['source']['return_days']:,} listening days")
                    expect(rows.last.locator('.playlist-influence-plays')).to_have_text('Varies')
                    expect(rows.last.locator('.playlist-influence-genres')).to_have_count(0)
                    section.screenshot(path=report_file(f'influences-{width}.png'))
                    rows.first.click()
                    page.mouse.move(0, 0)
                    expect(rows.first).to_have_attribute('aria-pressed', 'true')
                    expect(section.get_by_role('link', name='Open album', exact=True).filter(
                        visible=True)).to_be_visible()
                    section.screenshot(path=report_file(f'influences-selected-{width}.png'))
                    page.keyboard.press('Escape')
                    expect(rows.first).to_have_attribute('aria-pressed', 'false')
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        Path(report_file('influence-evidence.json')).write_text(json.dumps(evidence, indent=2))
