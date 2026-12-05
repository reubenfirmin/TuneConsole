"""Read a private copy of the user's catalog with its local files available."""

from contextlib import closing
from socket import socket

import pytest
import uvicorn
from fastapi.testclient import TestClient
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.library_image.mixed_sources import recording_cases
from tests.live_server import LiveServer
from yt_playlist.core.music_api_contract import CreateMusicPlaylist, PlayMusic
from yt_playlist.core.store import Store
from yt_playlist.core import updatecheck
from yt_playlist.library.music_api_composition import music_api
from yt_playlist.web.app import create_app


def test_real_catalog_mixed_playlist_keeps_order_and_exact_source_choices(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        ids, sources = recording_cases(store)
        local_only, dual, youtube_only = ids
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            api = music_api(app.state.ctx)
            choices = [
                {'track_id': local_only},
                {'track_id': dual, 'source_pin_id': sources[dual]['local']['id']},
                {'track_id': dual, 'source_pin_id': sources[dual]['youtube']['id']},
                {'track_id': youtube_only},
            ]
            created = api.create_playlist(CreateMusicPlaylist(name='Private mixed source check', tracks=choices))
            assert created['status'] == 'confirmed', created
            playlist = store.playlists.device_playlist(created['playlist_id'])
            assert [entry['recording_id'] for entry in playlist['entries']] == [local_only, dual, dual, youtube_only]
            assert [entry['source_pin_id'] for entry in playlist['entries']] == [
                None, sources[dual]['local']['id'], sources[dual]['youtube']['id'], None,
            ]
            queue = api.queue(PlayMusic(kind='playlist', id=created['playlist_id']))
            assert [entry['recordingId'] for entry in queue] == [local_only, dual, dual, youtube_only]
            assert queue[0]['localId'] == sources[local_only]['local']['local_id']
            assert queue[1]['localId'] == sources[dual]['local']['local_id']
            assert queue[2]['videoId'] == sources[dual]['youtube']['video_id']
            assert queue[3]['videoId'] == sources[youtube_only]['youtube']['video_id']


@pytest.mark.browser
def test_real_catalog_mixed_playlist_uses_the_standard_playlist_page(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        ids, _ = recording_cases(store)
        local_only, dual, youtube_only = ids
        app = create_app(store, dict, background_work=False)
        api = music_api(app.state.ctx)
        created = api.create_playlist(CreateMusicPlaylist(name='Private mixed source check', tracks=[
            {'track_id': local_only}, {'track_id': dual}, {'track_id': youtube_only},
        ]))
        assert created['status'] == 'confirmed', created
        with socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port,
                                                  log_level='warning'))
            with LiveServer(server, sockets=[listener]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(f'http://127.0.0.1:{port}/playlist/{created["playlist_id"]}', timeout=90000)
                expect(page.get_by_role('heading', name='Private mixed source check')).to_be_visible()
                rows = page.locator('#playlist-track-body tr')
                expect(rows).to_have_count(3)
                for index, recording in enumerate(ids):
                    expect(rows.nth(index).locator(f'a[href="/track/recording/{recording}"]').first).to_be_visible()
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                page.screenshot(path=report_file('real-mixed-playlist.png'), full_page=True)
                rows.nth(1).get_by_role('button', name='More actions', exact=False).click()
                page.get_by_role('menuitem', name='Choose audio source').click()
                dialog = page.get_by_role('dialog', name='Choose audio source')
                expect(dialog).to_be_visible()
                expect(dialog.get_by_label('Local music only')).to_be_visible()
                expect(dialog.get_by_label('YouTube only')).to_be_visible()
                expect(dialog.locator('input[type="radio"]:visible')).to_have_count(3)
                dialog.screenshot(path=report_file('real-mixed-source-choice.png'))
                dialog.get_by_text('Pin one specific copy').click()
                pins = dialog.locator('input[value^="pin:"]')
                expect(pins).to_have_count(2)
                expect(dialog.locator('input[type="radio"]:visible')).to_have_count(5)
                dialog.screenshot(path=report_file('real-mixed-source-pin.png'))
                pins.last.check()
                with page.expect_navigation():
                    dialog.get_by_role('button', name='Use this source').click()
                rows = page.locator('#playlist-track-body tr')
                rows.nth(1).get_by_role('button', name='More actions', exact=False).click()
                page.get_by_role('menuitem', name='Choose audio source').click()
                expect(dialog.locator('input[value^="pin:"]').last).to_be_checked()
