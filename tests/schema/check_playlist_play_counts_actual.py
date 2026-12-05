"""Read the reported playlist's listening counts in a managed private library."""
from collections import Counter
from contextlib import closing
import json
import socket
from time import perf_counter

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_playlist_play_counts_actual_library(page, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a managed private library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        playlist = store.playlists.get_playlist(902)
        if playlist is None:
            pytest.skip('The captured library has no reported playlist 902')
        exact = store.conn.execute('SELECT account_id,identity_key,day FROM play_event_subjects').fetchall()
        expected = Counter(row['identity_key'] for row in exact)
        exact_days = {tuple(row) for row in exact}
        coarse_days = {tuple(row) for row in store.conn.execute(
            'SELECT account_id,identity_key,day FROM listening_observation_subjects WHERE day IS NOT NULL')}
        expected.update(row[1] for row in coarse_days - exact_days)
        rows = store.charts.playlist_tracks_detail(playlist.id)
        assert all(row['plays'] == expected[row['identity_key']] for row in rows)
        assert len(rows) == 12 and all(row['plays'] > 0 for row in rows)
        ids = [row['recording_id'] for row in rows]
        start = perf_counter()
        counts = store.charts.track_play_counts(ids, [])
        milliseconds = (perf_counter() - start) * 1000
        assert [counts['recordings'][str(row['recording_id'])] for row in rows] == [row['plays'] for row in rows]
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                response = page.goto(f'http://127.0.0.1:{port}/playlist/{playlist.id}')
                assert response.ok
                expect(page.locator('#playlist-track-body .track-plays')).to_have_text([
                    str(row['plays']) for row in rows])
                expect(page.locator('#playlist-total-plays')).to_have_text(str(sum(row['plays'] for row in rows)))
                page.screenshot(path=report_file('playlist-plays.png'), full_page=True)
        report = {'playlist': playlist.id, 'track_counts': [row['plays'] for row in rows],
                  'refresh_query_ms': milliseconds, 'exact_events': len(exact)}
        print(json.dumps(report))
        report_file('playlist-plays.json').write_text(json.dumps(report, indent=2) + '\n')
