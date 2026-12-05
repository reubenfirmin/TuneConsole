"""Capture the guest page with the user's collection on a private snapshot."""

from contextlib import closing
import socket

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.core.taste_share import build_profile, decode_profile, encode_profile
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_actual_library_guest_page(page, monkeypatch, tmp_path):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        document = decode_profile(encode_profile(build_profile(store, 1_800_000_000)))
        assert len(document['playlists']) >= 90
        assert len(document['albums']) >= 260
        app = create_app(store, lambda: {}, now_fn=lambda: 1_800_000_000, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.goto(f'http://127.0.0.1:{port}/setup')
                page.get_by_role('button', name='Tools', exact=True).click()
                expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
                share_link = page.locator('.tools-pop a[href="/share"]')
                expect(share_link).to_be_visible()
                page.screenshot(path=report_file('setup-tools-menu.png'), full_page=True)
                player = page.locator('.global-now-playing-slot').element_handle()
                page.locator('.tools-pop a[href="/taste"]').click()
                expect(page.get_by_role('heading', name='Taste Model', exact=True)).to_be_visible()
                page.get_by_role('button', name='Tools', exact=True).click()
                expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
                expect(share_link).to_be_visible()
                expect(page.locator('.guest-nav-link')).to_be_hidden()
                assert player.evaluate('node => node.isConnected')
                page.screenshot(path=report_file('taste-tools-menu.png'), full_page=True)
                share_link.click()
                expect(page.get_by_role('heading', name='Share your collection')).to_be_visible()
                download_link = page.get_by_role('link', name='Download my collection')
                download_link.hover()
                page.screenshot(path=report_file('collection-download-hover.png'), full_page=True)
                with page.expect_download(timeout=30000) as pending:
                    download_link.click()
                download = pending.value
                assert download.failure() is None
                saved = tmp_path / download.suggested_filename
                download.save_as(saved)
                downloaded = decode_profile(saved.read_bytes())
                assert downloaded == document
                expect(page.get_by_role('heading', name='Share your collection')).to_be_visible()
                page.get_by_role('button', name='Tools', exact=True).click()
                expect(page.locator('.tools-pop')).to_be_visible()
                expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
                expect(share_link).to_be_visible()
                expect(page.locator('.guest-nav-link')).to_be_hidden()
                expect(page.locator('.tools-pop a')).to_have_text([
                    'Setup', 'Playlist organizer', 'Enrichment', 'Taste model', 'Share your collection',
                    'Discovery pools', 'Audit', 'Custom commands', 'Local MCP'])
                page.screenshot(path=report_file('collection-tools-menu.png'), full_page=True)
                page.get_by_role('button', name='Tools', exact=True).click()
                with page.expect_file_chooser() as chosen_file:
                    page.get_by_role('button', name='Choose file', exact=True).click()
                chosen_file.value.set_files(saved)
                expect(page.locator('.setup-selected-file')).to_contain_text(download.suggested_filename)
                expect(page.get_by_label('Text file type')).to_be_hidden()
                page.set_viewport_size({'width': 1024, 'height': 900})
                page.screenshot(path=report_file('collection-selected-file-1024.png'), full_page=True)
                page.get_by_role('button', name='Open as guest').click()
                page.set_viewport_size({'width': 1440, 'height': 900})
                expect(page.get_by_role('heading', name='Guest music')).to_be_visible()
                expect(page.locator('.guest-nav-link')).to_be_visible()
                expect(page.locator('.tools-menu')).to_be_hidden()
                expect(page.locator('[data-collection-source]')).to_have_count(
                    len(document['playlists']) + len(document['albums']) + 1)
                expect(page.locator('.taste-share-collection-card:visible')).to_have_count(24)
                play_mix = page.locator('[data-play-source="mix"]')
                expect(play_mix).to_be_visible()
                assert play_mix.bounding_box()['y'] + play_mix.bounding_box()['height'] < 900
                page.screenshot(path=report_file('guest-actual-library.png'), full_page=True)
                page.set_viewport_size({'width': 1024, 'height': 900})
                assert play_mix.bounding_box()['y'] + play_mix.bounding_box()['height'] < 900
                page.screenshot(path=report_file('guest-actual-library-1024.png'), full_page=True)
                page.set_viewport_size({'width': 1440, 'height': 900})
                album_index = len(document['albums']) // 2
                album = document['albums'][album_index]
                page.get_by_role('button', name='Albums', exact=True).click()
                page.locator('#taste-share-collection-search').fill(album['title'])
                chosen = page.locator(f'[data-collection-source="album:{album_index}"]')
                expect(chosen).to_be_visible()
                chosen.locator('summary').click()
                expect(chosen.locator('.taste-share-songs li').first).to_be_visible()
                chosen.locator('[data-copy-source]').click()
                expect(page.locator('#taste-share-copy-source')).to_have_value(f'album:{album_index}')
                expect(page.locator('#taste-share-copy-name')).to_have_value(album['title'])
