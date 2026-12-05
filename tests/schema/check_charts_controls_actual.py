"""Exercise Charts controls against a private managed library."""
from contextlib import closing
import json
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
def test_top_songs_controls_actual_library(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        songs = store.charts.top_tracks()
        assert songs and all(song['recording_id'] for song in songs)
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.route('**/api/music/play', lambda route: route.fulfill(json={'status': 'playing'}))
                page.goto(f'http://127.0.0.1:{port}/setup')
                charts_link = page.get_by_role('link', name='Charts', exact=True)
                expect(charts_link).to_be_visible()
                charts_link.click()
                top_songs = page.get_by_role('button', name='Top songs', exact=True)
                expect(top_songs).to_be_visible()
                top_songs.click()
                expect(page.get_by_text('History', exact=True)).not_to_be_visible()
                expect(page.get_by_role('button', name='How to read', exact=True)).not_to_be_visible()
                expect(page.get_by_text('Ranked by days heard.', exact=False)).not_to_be_visible()
                panel = page.locator('.chart-panel').filter(has=page.get_by_role('columnheader', name='Song', exact=True))
                expect(panel.locator('tbody tr')).to_have_count(len(songs))
                first = panel.locator('tbody tr').first
                expect(first.get_by_role('link', name=songs[0]['title'], exact=True)).to_be_visible()
                play = first.get_by_role('button', name='Play ' + songs[0]['title'], exact=True)
                page.get_by_role('heading', name='Charts', exact=True).hover()
                expect(play).not_to_be_focused()
                expect(play).to_have_css('opacity', '0')
                page.screenshot(path=report_file('chart-songs-idle.png'))
                first.locator('.pl-cover').hover()
                expect(play).to_have_css('opacity', '1')
                expect(play.locator('svg')).to_be_visible()
                page.screenshot(path=report_file('chart-songs-hover.png'))
                with page.expect_request(lambda r: r.url.endswith('/api/music/play') and r.method == 'POST') as started:
                    play.click()
                assert started.value.post_data_json == {'kind': 'track', 'id': songs[0]['recording_id']}
                page.get_by_role('heading', name='Charts', exact=True).hover()
                expect(play).to_be_focused()
                expect(play).to_have_css('opacity', '1')
                play.press('Shift+Tab')
                expect(play).not_to_be_focused()
                expect(play).to_have_css('opacity', '0')
                page.keyboard.press('Tab')
                expect(play).to_be_focused()
                expect(play).to_have_css('opacity', '1')
                page.screenshot(path=report_file('chart-songs.png'))
                report_file('chart-songs.json').write_text(json.dumps({
                    'entry_point': 'Setup > sidebar Charts > Top songs',
                    'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                    'songs': len(songs), 'first_song': songs[0], 'request': started.value.post_data_json}, indent=2) + '\n')


@pytest.mark.browser
@pytest.mark.parametrize('view,dimension,headings', [
    ('artists', 'artist', ['#', '', 'Artist', 'share of listening days', 'vs library']),
])
def test_ranking_controls_actual_library(page, monkeypatch, view, dimension, headings):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(f'http://127.0.0.1:{port}/charts?view={view}')
                table = page.locator(f'table[data-dimension="{dimension}"]')
                expect(table).to_be_visible()
                expect(table.locator('thead th')).to_have_text(headings)
                expect(page.get_by_text('History', exact=True)).not_to_be_visible()
                expect(page.get_by_role('button', name='How to read', exact=True)).not_to_be_visible()
                expect(page.get_by_text('Ranked by days heard.', exact=False)).not_to_be_visible()
                count = table.locator('tbody tr').count()
                assert count > 0
                assert all(row.locator('td').count() == len(headings) for row in table.locator('tbody tr').all())
                page.screenshot(path=report_file(f'chart-{view}.png'))
                report_file(f'chart-{view}.json').write_text(json.dumps({
                    'rows': count, 'headings': headings}, indent=2) + '\n')
