"""Render the reported Bullet credits using a private actual-library snapshot."""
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
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_bullet_has_one_fluke_credit_on_air_and_in_versions(page, monkeypatch):
    report = {'chromium': page.context.browser.version,
              'controlled_state': 'On Air menu only; actual Bullet credits and normal /radio/status presentation.',
              'playback': 'No playback actions or connected provider clients.'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        bullet = dict(store.conn.execute('''
            SELECT id,recording_id,identity_key key,video_id,title,artist,thumbnail
            FROM catalog_tracks WHERE video_id='YjCmvLnPEUg'
        ''').fetchone())
        assert bullet['title'] == 'Bullet' and bullet['artist'] == 'Fluke'
        credits = store.artists.track_credits(bullet['id'])
        assert len(credits) == 1 and credits[0]['credit'] == 'Fluke'
        identity = credits[0]['artist_id']
        assert len(credits[0]['browse_ids']) == 2
        providers_before = [tuple(row) for row in store.conn.execute(
            'SELECT * FROM artist_provider_ids WHERE artist_id=? ORDER BY provider,provider_id', (identity,))]
        others = [dict(row) for row in store.conn.execute('''
            SELECT id,recording_id,identity_key key,video_id,title,artist,thumbnail
            FROM catalog_tracks WHERE video_id IS NOT NULL AND artist<>'Fluke' ORDER BY id LIMIT 3
        ''')]
        assert len(others) == 3
        state = {'active': True, 'starting': False, 'app_owned': True, 'can_play_songs': False,
                 'episode_id': 'credit-presentation-only', 'playlist_id': 'PL_CREDIT_PRESENTATION', 'local_id': None,
                 'title': 'Radio Session', 'tracks': [others[0]], 'history': [others[0]],
                 'history_count': 1, 'position': 0,
                 'directions': [{'id': f'credit-{slot}', 'slot': slot, 'active': slot == 1,
                                 'tracks': [song]} for slot, song in enumerate([others[0], bullet, *others[1:]])]}
        app = create_app(store, dict, background_work=False)
        monkeypatch.setattr(app.state.local_music, 'schedule_identification', lambda **kwargs: None)
        monkeypatch.setattr(app.state.ctx.radio, 'prepare', lambda: None)
        monkeypatch.setattr(app.state.ctx.radio, 'state', lambda **kwargs: state)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            base = f'http://127.0.0.1:{port}'
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                response = page.goto(base + '/?panel=radio#radio', timeout=90000)
                assert response is not None and response.ok, page.locator('body').inner_text()
                card = page.locator('.radio-proposed-track[data-video-id="YjCmvLnPEUg"]')
                artist = card.locator('.radio-proposed-artist')
                try:
                    expect(artist).to_be_visible(timeout=15000)
                except AssertionError:
                    page.screenshot(path=report_file('2031-bullet-menu-failure.png'), full_page=True)
                    report_file('2031-bullet-menu-failure.html').write_text(page.content())
                    raise
                expect(artist).to_have_text('Fluke')
                expect(artist.get_by_role('link', name='Fluke', exact=True)).to_have_count(1)
                expect(artist.get_by_role('link')).to_have_attribute('href', f'/artist?artist_id={identity}')
                report['on_air_credit'] = artist.inner_text()
                report['served_menu'] = page.request.get(base + '/radio/status').json()['directions'][1]
                assert len(report['served_menu']['tracks'][0]['artist_links']) == 1
                page.screenshot(path=report_file('2031-bullet-on-air.png'), full_page=True)
                with page.expect_response(base + f'/track/recording/{bullet["recording_id"]}', timeout=90000) as opened_track:
                    card.get_by_role('link', name='Bullet', exact=True).click()
                assert opened_track.value.ok
                expect(page.locator('.track-detail h1')).to_have_text('Bullet', timeout=15000)
                versions = page.locator('#track-variants tr[data-vid="YjCmvLnPEUg"] [data-artist-credit]')
                expect(versions).to_have_count(1)
                expect(versions).to_have_text('Fluke')
                expect(versions.get_by_role('link')).to_have_count(1)
                expect(versions.get_by_role('link')).to_have_attribute('href', f'/artist?artist_id={identity}')
                report['versions_credit'] = versions.inner_text()
                page.screenshot(path=report_file('2031-bullet-versions.png'), full_page=True)
                report['entry_point'] = 'On Air > Bullet title > Track Versions'
                report['asset_version'] = page.locator('meta[name="app-asset-version"]').get_attribute('content')
        assert [tuple(row) for row in store.conn.execute(
            'SELECT * FROM artist_provider_ids WHERE artist_id=? ORDER BY provider,provider_id', (identity,))] == providers_before
        report['credits'] = credits
        report['provider_ids_unchanged'] = True
        report['source_hashes'] = {name: hashlib.sha256(Path('src/yt_playlist', name).read_bytes()).hexdigest()
                                   for name in ('repos/artists.py', 'rec/album_notes.py')}
        report_file('2031-bullet-credits.json').write_text(json.dumps(report, indent=2) + '\n')
