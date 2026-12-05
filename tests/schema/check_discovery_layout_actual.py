"""Check Discover placeholder overflow on a managed actual-library snapshot."""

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


@pytest.mark.browser
def test_discovery_sections_have_space_between_content_and_next_heading(page, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, dict, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                # Make failure deterministic rather than relying on container networking.
                page.route('https://**', lambda route: route.abort())
                observed = []
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    page.goto(f'http://127.0.0.1:{port}/')
                    page.get_by_role('tab', name='Discover', exact=True).click()
                    expect(page.locator('#discovery-track-grid .tile').first).to_be_visible()
                    page.locator('#home-discovery .tile-cover img').evaluate_all('''images => images.forEach(image => {
                      image.dispatchEvent(new Event('error'));
                    })''')
                    page.evaluate('document.fonts.ready')
                    measured = page.evaluate('''() => {
                      const root = document.getElementById('home-discovery');
                      const bounds = el => {
                        const b = el.getBoundingClientRect();
                        return {top:b.top + scrollY, bottom:b.bottom + scrollY};
                      };
                      const albums = root.querySelector('#album-grid');
                      const artists = root.querySelector('#new-artist-grid');
                      const songs = root.querySelector('#discovery-track-grid');
                      const headings = [...root.querySelectorAll('h2.section')];
                      const visibleArtBottom = grid => Math.max(...[...grid.querySelectorAll('.tile-image')]
                        .filter(el => el.getClientRects().length)
                        .map(el => bounds(el).bottom));
                      return {
                        album_grid:bounds(albums), artist_heading:bounds(headings[1]),
                        artist_grid:bounds(artists), song_heading:bounds(headings[2]),
                        song_grid:bounds(songs),
                        album_art_bottom:visibleArtBottom(albums),
                        artist_art_bottom:visibleArtBottom(artists)
                      };
                    }''')
                    measured['width'] = width
                    measured['album_to_artist_gap'] = measured['artist_heading']['top'] - measured['album_grid']['bottom']
                    measured['artist_to_song_gap'] = measured['song_heading']['top'] - measured['artist_grid']['bottom']
                    measured['album_art_to_artist_gap'] = measured['artist_heading']['top'] - measured['album_art_bottom']
                    measured['artist_art_to_song_gap'] = measured['song_heading']['top'] - measured['artist_art_bottom']
                    observed.append(measured)
                    page.screenshot(path=report_file(f'discovery-layout-{width}.png'), full_page=True)
                report_file('discovery-layout.json').write_text(json.dumps(observed, indent=2))
                assert all(item['album_art_to_artist_gap'] >= 12 and item['artist_art_to_song_gap'] >= 12 for item in observed), observed
