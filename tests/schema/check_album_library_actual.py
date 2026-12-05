"""Exercise the reported album's membership controls on a private snapshot."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import platform
import re
import socket
from threading import Event
from time import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_oto_unsaves_all_original_accounts_without_a_dialog(page, monkeypatch):
    report = {'python': platform.python_version(), 'chromium': page.context.browser.version,
              'provider': 'Controlled acknowledgements; original Oto metadata and account memberships retained.'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        album, = [row for row in store.collection.get_saved_albums()
                  if row['title'].casefold() == 'oto' and row['artist'].casefold() == 'fluke']
        browse = album['browse']
        owners = store.collection.saved_album_owners(browse)[browse]
        assert len(owners) >= 2 and all(owner['account_id'] is not None and owner['active'] for owner in owners)
        before = store.collection.saved_album_ids()
        entered, release = Event(), Event()
        release.set()

        class AlbumClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.rated = []

            def get_album(self, requested):
                assert requested == browse
                return {'audioPlaylistId': 'controlled-oto-playlist', 'title': album['title'],
                        'artists': [{'name': album['artist']}], 'year': album['year']}

            def rate_playlist(self, playlist, rating):
                self.rated.append((playlist, rating))
                entered.set()
                assert release.wait(30)

        clients = {owner['account_id']: AlbumClient() for owner in owners}
        app = create_app(store, lambda: clients, background_work=False)
        monkeypatch.setattr(app.state.local_music, 'schedule_identification', lambda **kwargs: None)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            base = f'http://127.0.0.1:{port}'
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(base + '/setup')
                page.locator('.topbar a[href="/albums"]').click()
                page.get_by_role('link', name='Saved in YouTube', exact=True).click()
                control = page.locator(f'[data-album-library="{browse}"]')
                expect(control.get_by_role('button', name='Unsave', exact=True)).to_be_enabled(timeout=90000)
                page.evaluate("window.albumDocument = document")
                action = control.get_by_role('button', name='Unsave', exact=True)
                action.scroll_into_view_if_needed()
                page.evaluate("window.addEventListener('pointerdown', () => {window.albumClickScroll = scrollY}, {capture: true, once: true})")
                release.clear()
                try:
                    action.click()
                    assert entered.wait(15)
                    expect(control.get_by_role('button', name='Save', exact=True)).to_be_disabled()
                    expect(page.get_by_role('dialog', name='Unsave album', exact=True)).to_have_count(0)
                    assert page.evaluate('document === window.albumDocument && scrollY === window.albumClickScroll')
                    assert store.collection.saved_album_ids() == before
                    page.screenshot(path=report_file('oto-unsave-pending-1440.png'))
                finally:
                    release.set()
                expect(control.get_by_role('button', name='Save', exact=True)).to_be_enabled()
                assert page.evaluate('document === window.albumDocument && scrollY === window.albumClickScroll')
                assert store.collection.saved_album_ids() == before - {browse}
                assert browse not in store.collection.saved_album_owners(browse)
                assert all(client.rated == [('controlled-oto-playlist', 'INDIFFERENT')] for client in clients.values())
                page.screenshot(path=report_file('oto-unsave-confirmed-1440.png'))
                page.reload()
                expect(control).to_have_count(0)
                report.update(album=album, original_owners=owners,
                              entry_point='Setup > Albums > Saved in YouTube > Oto Unsave',
                              asset_version=page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                              provider_writes={str(key): client.rated for key, client in clients.items()},
                              remaining_saved_albums=len(before) - 1)
                served = page.request.get(base + '/static/album-library.js')
                report['album_library_sha256'] = hashlib.sha256(served.body()).hexdigest()
                assert report['album_library_sha256'] == hashlib.sha256(Path('src/yt_playlist/web/static/album-library.js').read_bytes()).hexdigest()
                report_file('oto-unsave.json').write_text(json.dumps(report, indent=2) + '\n')


@pytest.mark.browser
def test_reported_album_updates_without_reloading(page, monkeypatch):
    report = {'python': platform.python_version(), 'chromium': page.context.browser.version,
              'provider': 'Controlled acknowledgements; original library metadata and ownership retained.'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        album, = [row for row in store.collection.get_saved_albums() if row['title'] == 'Desert Overcrowded']
        browse = album['browse']
        owners = store.collection.saved_album_owners(browse)[browse]
        report.update(album=album, original_owners=owners)
        entry = store.conn.execute('''
            SELECT p.id,p.title,s.recording_id FROM active_playlists p
            JOIN playlist_tracks pt ON pt.playlist_id=p.id
            JOIN track_sources s ON s.id=pt.track_id
            JOIN album_tracks at ON at.entry_id=s.id
            WHERE at.album_id=? ORDER BY p.id LIMIT 1
        ''', (store.collection.album_id(browse),)).fetchone()
        assert entry is not None
        report['playlist_entry'] = dict(entry)
        assert len(owners) == 1 and owners[0]['account_id'] is not None
        entered, release = Event(), Event()
        release.set()

        class AlbumClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.rated = []

            def get_album(self, requested):
                assert requested == browse
                return {'audioPlaylistId': 'controlled-audio-playlist', 'title': album['title'],
                        'artists': [{'name': album['artist']}], 'year': album['year'],
                        'type': 'Album', 'thumbnails': [{'url': album['thumbnail']}] if album['thumbnail'] else []}

            def rate_playlist(self, playlist, rating):
                self.rated.append((playlist, rating))
                entered.set()
                assert release.wait(45)

        clients = {account.id: AlbumClient() for account in store.accounts.get_accounts()}
        app = create_app(store, lambda: clients, background_work=False)
        monkeypatch.setattr(app.state.local_music, 'schedule_identification', lambda **kwargs: None)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            base = f'http://127.0.0.1:{port}'
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(base + '/setup')
                page.locator('.topbar a[href="/playlists"]').click()
                page.locator('main').get_by_role('link', name=entry['title'], exact=True).first.click()
                page.locator(f'#playlist-track-body a[href="/track/recording/{entry["recording_id"]}"]').first.click()
                report['entry_point'] = 'Setup > Playlists > existing playlist > song > Albums table'
                report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                response = page.request.get(base + '/static/album-library.js')
                assert response.ok
                report['album_library_sha256'] = hashlib.sha256(response.body()).hexdigest()
                assert report['album_library_sha256'] == hashlib.sha256(Path('src/yt_playlist/web/static/album-library.js').read_bytes()).hexdigest()
                table = page.get_by_role('table', name='Albums', exact=True)
                row = table.locator('tbody tr').filter(has=page.get_by_role('link', name=album['title'], exact=True))
                expect(row.get_by_role('button', name='Unsave', exact=True)).to_be_enabled(timeout=90000)
                row.scroll_into_view_if_needed()
                page.evaluate('window.albumDocument = document; window.albumScroll = scrollY')
                row_facts = row.locator('td').all_text_contents()[:-1]
                report['before_row'] = row_facts
                page.screenshot(path=report_file('album-library-track-before-1440.png'), full_page=True)
                for saved in (False, True):
                    entered.clear()
                    release.clear()
                    try:
                        row.get_by_role('button', name='Save' if saved else 'Unsave', exact=True).click()
                        assert entered.wait(15)
                        button = row.get_by_role('button', name='Unsave' if saved else 'Save', exact=True)
                        expect(button).to_be_disabled()
                        assert (browse in store.collection.saved_album_ids()) is not saved
                        assert page.evaluate('document === window.albumDocument && scrollY === window.albumScroll')
                        assert row.locator('td').all_text_contents()[:-1] == row_facts
                        page.screenshot(path=report_file(f'album-library-track-pending-{saved}-1440.png'), full_page=True)
                    finally:
                        release.set()
                    expect(button).to_be_enabled()
                    assert (browse in store.collection.saved_album_ids()) is saved
                    assert page.evaluate('document === window.albumDocument && scrollY === window.albumScroll')
                    page.reload()
                    expect(row.get_by_role('button', name='Unsave' if saved else 'Save', exact=True)).to_be_enabled()
                    row.scroll_into_view_if_needed()
                    page.evaluate('window.albumDocument = document; window.albumScroll = scrollY')
                page.set_viewport_size({'width': 1920, 'height': 1080})
                page.screenshot(path=report_file('album-library-track-confirmed-1920.png'), full_page=True)
                row.get_by_role('link', name=album['title'], exact=True).click()
                icon = page.locator('.album-release-hero .album-library')
                expect(icon).to_have_attribute('aria-pressed', 'true')
                for saved in (False, True):
                    current = icon
                    current.click()
                    expect(current).to_have_attribute('aria-pressed', str(saved).lower())
                    expect(current).to_be_enabled()
                    assert (browse in store.collection.saved_album_ids()) is saved
                    icon = current
                page.screenshot(path=report_file('album-library-album-confirmed-1920.png'), full_page=True)
                # Put the named real album in this private snapshot's Discovery
                # pool so its ordinary table exercises the same ownership reader.
                store.discovery.upsert_discovered_album(browse, album['artist'], album['title'],
                                                        album['year'], album['thumbnail'], time())
                page.get_by_role('button', name='Tools', exact=True).click()
                expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
                page.get_by_role('link', name='Discovery pools', exact=True).click()
                albums_tab = page.get_by_role('button', name=re.compile(r'^Albums \('))
                albums_tab.click()
                discovery = page.get_by_role('table', name='Discovery albums', exact=True)
                discovery_row = discovery.locator('tbody tr').filter(
                    has=page.get_by_role('link', name=album['title'], exact=True))
                expect(discovery_row).to_have_count(1)
                for saved in (False, True):
                    discovery_row.scroll_into_view_if_needed()
                    facts = discovery_row.locator('td').all_text_contents()[:-1]
                    page.evaluate('window.albumDocument = document; window.albumScroll = scrollY')
                    entered.clear()
                    release.clear()
                    try:
                        discovery_row.get_by_role('button', name='Save' if saved else 'Unsave', exact=True).click()
                        assert entered.wait(15)
                        button = discovery_row.get_by_role('button', name='Unsave' if saved else 'Save', exact=True)
                        expect(button).to_be_disabled()
                        assert page.evaluate('document === window.albumDocument && scrollY === window.albumScroll')
                        assert discovery_row.locator('td').all_text_contents()[:-1] == facts
                    finally:
                        release.set()
                    expect(button).to_be_enabled()
                    assert (browse in store.collection.saved_album_ids()) is saved
                    page.reload()
                    albums_tab.click()
                    expect(discovery_row.get_by_role('button', name='Unsave' if saved else 'Save', exact=True)).to_be_enabled()
                    discovery_row.scroll_into_view_if_needed()
                    page.screenshot(path=report_file(f'album-library-discovery-reloaded-{saved}-1920.png'))
                report['discovery_entry_point'] = 'Album > Tools > Discovery pools > Albums'
                report['controlled_discovery_pool_entry'] = browse
                report['discovery_reload_directions'] = ['Unsave', 'Save']
                report['discovery_source_sha256'] = {
                    filename: hashlib.sha256(Path(filename).read_bytes()).hexdigest()
                    for filename in ('src/yt_playlist/controllers/discovery_actions.py',
                                     'src/yt_playlist/web/context.py',
                                     'src/yt_playlist/web/templates/discovery.html')}
                report['provider_writes'] = {str(key): client.rated for key, client in clients.items()}
                report['after_owners'] = store.collection.saved_album_owners(browse)[browse]
                report['page_errors'] = errors
                assert not errors
                report_file('album-library-actual.json').write_text(json.dumps(report, indent=2) + '\n')
