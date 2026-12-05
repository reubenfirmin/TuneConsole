"""Inspect the reported Glory Box versions and their own album associations."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import socket

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library import track_detail
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_glory_box_lists_albums_of_each_displayed_version(page, monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        current = store.conn.execute("SELECT id FROM recordings WHERE title='Glory Box (Live)' "
                                     "AND artist LIKE '%Portishead%' ORDER BY id LIMIT 1").fetchone()
        assert current is not None
        track = store.tracks.recording_detail(current['id'])
        links = store.tracks.recording_relationships(track['source_key'])
        versions = track_detail.variants(store, track, links)
        ids = sorted({row['recording_id'] for row in versions})
        assert current['id'] in ids and len(ids) >= 3
        marks = ','.join('?' for _ in ids)
        memberships = [dict(row) for row in store.conn.execute(f'''
            SELECT DISTINCT a.id,a.title,a.year,a.thumbnail,COALESCE(at.recording_id,s.recording_id) recording_id
            FROM album_tracks at JOIN albums a ON a.id=at.album_id
            LEFT JOIN track_sources s ON s.id=at.entry_id
            WHERE at.recording_id IN ({marks}) OR s.recording_id IN ({marks})
            ORDER BY a.id,recording_id
        ''', (*ids, *ids))]
        expected = {row['id'] for row in memberships}
        assert any(row['title'] == 'Dummy' for row in memberships)
        assert any('Roseland' in row['title'] for row in memberships)
        albums = store.tracks.recording_albums(ids)
        assert {row['id'] for row in albums} == expected and len(albums) == len(expected)
        report.update(recording=current['id'], versions=versions, memberships=memberships, albums=albums)
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.goto(f'http://127.0.0.1:{port}/track/recording/{current["id"]}')
                table = page.get_by_role('table', name='Albums', exact=True)
                expect(table.locator('tbody tr')).to_have_count(len(expected))
                for album in albums:
                    row = table.locator('tbody tr').filter(has=page.get_by_role('link', name=album['album'], exact=True))
                    expect(row).to_have_count(1)
                    expect(row.locator('td').nth(2)).to_have_text(str(album['year'] or ''))
                    expect(row.locator('td').nth(3)).to_have_text(str(album['songs'] or ''))
                    expect(row.locator('td').nth(4)).to_have_text(str(album['n_pls'] or ''))
                    expect(row.locator('td').nth(5)).to_have_text(str(album['plays'] or ''))
                    expect(row.get_by_role('button', name='Unsave' if album['saved'] else 'Save', exact=True)).to_be_visible()
                    if album['thumb']:
                        # Expired remote images are removed by the shared widget.
                        # Its retained playback metadata still names this release's art.
                        artwork = json.loads(row.locator('.album-art-slot .pl-play').get_attribute('data-album-listening'))
                        assert artwork['thumbnail'] == album['thumb']
                        if row.locator('.album-art-slot img').count():
                            expect(row.locator('.album-art-slot img')).to_have_attribute('src', album['thumb'])
                        else:
                            expect(row.locator('.entity-thumbnail-placeholder')).to_be_visible()
                response = page.request.get(f'http://127.0.0.1:{port}/static/app-styles.css')
                assert response.status == 200
                digest = hashlib.sha256(response.body()).hexdigest()
                assert digest == hashlib.sha256(Path('src/yt_playlist/web/static/app-styles.css').read_bytes()).hexdigest()
                report['served_stylesheet_sha256'] = digest
                for width in (1440, 1024, 1920):
                    page.set_viewport_size({'width': width, 'height': 1100})
                    page.evaluate('document.fonts.ready')
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.screenshot(path=report_file(f'glory-box-albums-{width}.png'), full_page=True)
        report_file('glory-box-albums.json').write_text(json.dumps(report, indent=2))
