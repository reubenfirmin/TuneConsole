"""Measure ordinary playlist CRUD in a private actual-library browser instance."""
from contextlib import closing
import json
import socket
import time
from urllib.parse import urlsplit

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_ordinary_playlist_create_read_update_delete(page, monkeypatch):
    evidence = {'scope': 'Private actual-library snapshot, controlled provider, no audio',
                'steps': [], 'requests': [], 'errors': []}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed private actual-library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    page.set_viewport_size({'width': 1600, 'height': 1000})
    page.set_default_timeout(30000)
    page.on('pageerror', lambda error: evidence['errors'].append(str(error)))

    def completed(request):
        if request.resource_type in ('document', 'fetch', 'xhr'):
            response = request.response()
            evidence['requests'].append({'method': request.method, 'path': urlsplit(request.url).path,
                'status': response.status if response else None, 'timing': request.timing})

    page.on('requestfinished', completed)

    def measure(action, click, observed):
        started = time.monotonic()
        step = {'action': action, 'first_request': len(evidence['requests'])}
        try:
            click()
            observed()
            step.update(seconds_to_result=time.monotonic() - started, url=page.url)
            step['last_request'] = len(evidence['requests'])
        except Exception as error:
            step.update(seconds_until_failure=time.monotonic() - started, error=str(error))
            raise
        finally:
            evidence['steps'].append(step)
            report_file('2059-crud-observed.json').write_text(json.dumps(evidence, indent=2))
            page.screenshot(path=report_file(f'2059-crud-{len(evidence["steps"]):02d}.png'))

    with closing((store := Store(path)).conn):
        store.init_schema()
        clients = {account.id: FakeClient() for account in store.accounts.get_accounts()}
        app = create_app(store, lambda: clients, background_work=False)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            base = f'http://127.0.0.1:{listener.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='warning'))
            with LiveServer(server, sockets=[listener]):
                page.goto(base + '/playlists')
                source = page.locator('a.ptitle:visible').filter(has_text='Part Three').first
                expect(source).to_be_visible()
                source_row = source.locator('xpath=ancestor::tr')
                source_id = int(source_row.get_attribute('data-playlist-id'))
                original = store.charts.playlist_tracks_detail(source_id)
                evidence.update(source_id=source_id, source_tracks=len(original))
                name = 'Review private copy 2059'
                renamed = name + ' renamed'
                group = 'Review private group 2059'

                measure('Select a playlist', lambda: source_row.locator('input[type=checkbox]').check(),
                        lambda: expect(page.locator('.pl-actionbar')).to_be_visible())
                measure('Open Copy', lambda: page.get_by_role('button', name='Copy', exact=True).click(),
                        lambda: expect(page.get_by_placeholder('New playlist name')).to_be_visible())
                page.get_by_placeholder('New playlist name').fill(name)
                copy_link = page.locator('a.ptitle:visible').filter(has_text=name).first
                measure('Save a new playlist copy',
                        lambda: page.locator('.modal-backdrop:visible').get_by_role('button', name='Save', exact=True).click(),
                        lambda: expect(copy_link).to_be_visible(timeout=30000))
                copy_id = int(copy_link.locator('xpath=ancestor::tr').get_attribute('data-playlist-id'))
                evidence['copy_id'] = copy_id
                measure('Open the copied playlist', lambda: copy_link.click(),
                        lambda: expect(page.locator('main h1')).to_have_text(name, timeout=30000))
                assert len(store.charts.playlist_tracks_detail(copy_id)) == len(original)
                page.locator('main h1').click()
                page.locator('input.title-input').fill(renamed)
                measure('Save a playlist rename', lambda: page.locator('input.title-input').press('Enter'),
                        lambda: expect(page.locator('main h1')).to_have_text(renamed, timeout=30000))
                assert store.playlists.get_playlist(copy_id).title == renamed

                nav = page.get_by_role('navigation', name='Main navigation')
                copy_row = page.locator(f'tr[data-playlist-id="{copy_id}"]:visible').first
                measure('Return to the playlist list',
                        lambda: nav.get_by_role('link', name='Playlists', exact=True).click(),
                        lambda: expect(copy_row).to_be_visible(timeout=30000))
                copy_row.locator('input[type=checkbox]').check()
                measure('Open Group', lambda: page.locator('.pl-actionbar').get_by_role('button', name='Group', exact=True).click(),
                        lambda: expect(page.get_by_placeholder('e.g. Workout')).to_be_visible())
                page.get_by_placeholder('e.g. Workout').fill(group)
                measure('Save a playlist group',
                        lambda: page.locator('.modal-backdrop:visible').get_by_role('button', name='Save', exact=True).click(),
                        lambda: expect(copy_row).to_contain_text(group, timeout=30000))
                copy_row.locator('input[type=checkbox]').check()
                measure('Delete the copied playlist',
                        lambda: page.locator('.pl-actionbar').get_by_role('button', name='Delete', exact=True).click(),
                        lambda: expect(copy_row).to_be_hidden(timeout=30000))
                assert store.conn.execute('SELECT 1 FROM active_playlists WHERE id=?', (copy_id,)).fetchone() is None
                assert len(store.charts.playlist_tracks_detail(source_id)) == len(original)
                evidence['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
                assert not evidence['errors']
        report_file('2059-crud-observed.json').write_text(json.dumps(evidence, indent=2))
