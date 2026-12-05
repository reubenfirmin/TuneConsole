"""Check playlist-playback attribution on a private actual-library snapshot."""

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
def test_playlist_chart_uses_actual_playlist_sessions(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        sessions = store.charts.playlist_session_starts()
        assert sessions, 'The actual library has no attributed playlist sessions to review'
        played = {pid for pid, _ in sessions}
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(f'http://127.0.0.1:{port}/charts?view=playlists')
                expect(page.get_by_text('History', exact=True)).not_to_be_visible()
                expect(page.get_by_role('button', name='How to read', exact=True)).not_to_be_visible()
                expect(page.get_by_text('Ranked by days heard.', exact=False)).not_to_be_visible()
                table = page.locator('table[data-dimension="playlist"]')
                expect(table).to_be_visible()
                expect(table.locator('thead th')).to_have_text(
                    ['#', '', 'Playlist', 'share of playlist plays'])
                links = table.locator('tbody tr .tklabel a')
                count = links.count()
                assert count > 0
                shown = []
                for link in links.all():
                    href = link.get_attribute('href')
                    assert href.startswith('/playlist/')
                    pid = int(href.rsplit('/', 1)[1])
                    assert pid in played, f'Chart shows playlist {pid} without its own session'
                    shown.append({'id': pid, 'name': link.inner_text()})
                page.screenshot(path=report_file('chart-playlists.png'))
                report_file('chart-playlists.json').write_text(json.dumps({
                    'sessions': len(sessions), 'played_playlists': len(played),
                    'chart_rows': count, 'first_rows': shown[:10]}, indent=2) + '\n')
