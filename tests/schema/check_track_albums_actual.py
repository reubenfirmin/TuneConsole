"""Check the track's album presentation on a private actual-library snapshot."""
import socket
import json
from collections import Counter
from contextlib import closing
from datetime import datetime
from time import perf_counter
from zoneinfo import ZoneInfo

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


@pytest.mark.browser_context_args(timezone_id='America/Costa_Rica', locale='en-US')
def test_track_albums_show_library_metadata(page, monkeypatch):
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
                # Reach history as a listener would, from a saved playlist's song.
                entry = store.conn.execute('''
                    SELECT p.id,p.title FROM active_playlists p
                    JOIN playlist_tracks pt ON pt.playlist_id=p.id
                    JOIN track_sources s ON s.id=pt.track_id
                    WHERE s.recording_id=367 ORDER BY p.id LIMIT 1
                ''').fetchone()
                assert entry is not None
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.goto(f'http://127.0.0.1:{port}/setup')
                page.locator('.topbar a[href="/playlists"]').click()
                page.locator('main').get_by_role('link', name=entry['title'], exact=True).first.click()
                page.locator('#playlist-track-body a[href="/track/recording/367"]').first.click()
                expect(page.get_by_role('heading', name='Listening history', exact=True)).to_be_visible()
                page.locator('#track-history').scroll_into_view_if_needed()
                page.screenshot(path=report_file('track-history-playlist-entry.png'), full_page=True)
                for recording in (367, 559):
                    started = perf_counter()
                    from yt_playlist.library import track_detail
                    track = store.tracks.recording_detail(recording)
                    relationships = store.tracks.recording_relationships(track['source_key'])
                    versions = track_detail.variants(store, track, relationships)
                    albums = store.tracks.recording_albums([recording, *(row['recording_id'] for row in versions)])
                    artwork = {}
                    for album in albums:
                        release = store.conn.execute(
                            'SELECT thumbnail FROM albums WHERE id=?', (album['id'],)).fetchone()
                        member_art = {row[0] for row in store.conn.execute('''
                            SELECT s.effective_thumbnail FROM album_tracks at
                            JOIN track_sources s ON s.id=at.entry_id
                            WHERE at.album_id=? AND NULLIF(s.effective_thumbnail,'') IS NOT NULL
                        ''', (album['id'],))}
                        artwork[album['id']] = {'release': release['thumbnail'], 'members': sorted(member_art)}
                        if release['thumbnail']:
                            assert album['thumb'] == release['thumbnail']
                        elif member_art:
                            assert album['thumb'] in member_art
                        else:
                            assert album['thumb'] is None
                    report_file(f'track-album-facts-{recording}.json').write_text(json.dumps({
                        'albums': albums,
                        'artwork_provenance': artwork,
                        'providers': [dict(row) for row in store.conn.execute(
                            'SELECT * FROM album_provider_ids WHERE album_id IN (' +
                            ','.join('?' for album in albums) + ')', [album['id'] for album in albums])],
                        'sources': store.tracks.recording_variant_inputs([recording]),
                    }, indent=2))
                    print(f'ALBUMS_{recording}: {(perf_counter() - started) * 1000:.2f} ms; {albums}')
                    assert albums and all({'songs', 'n_pls', 'plays', 'thumb', 'year', 'saved'} <= row.keys()
                                          for row in albums)
                    for width in (1440, 1024):
                        page.set_viewport_size({'width': width, 'height': 900})
                        response = page.goto(f'http://127.0.0.1:{port}/track/recording/{recording}', timeout=90000)
                        assert response.ok
                        expect(page.get_by_role('heading', name='Versions', exact=True)).to_be_visible()
                        table = page.get_by_role('table', name='Albums', exact=True)
                        expect(table.locator('tbody tr')).to_have_count(len(albums))
                        for album, row in zip(albums, table.locator('tbody tr').all()):
                            expect(row.locator('td').nth(1)).to_have_text(album['album'])
                            expect(row.locator('td').nth(2)).to_have_text(str(album['year'] or ''))
                            expect(row.locator('td').nth(3)).to_have_text(str(album['songs'] or ''))
                            expect(row.locator('td').nth(4)).to_have_text(str(album['n_pls'] or ''))
                            expect(row.locator('td').nth(5)).to_have_text(str(album['plays'] or ''))
                            if album['browse']:
                                expect(row.get_by_role('button', name='Unsave' if album['saved'] else 'Save', exact=True)).to_be_visible()
                            assert row.locator('.album-art-slot').bounding_box()['height'] == 48
                            if not album['thumb']:
                                expect(row.locator('.album-art-slot img')).to_have_count(0)
                        variants = page.get_by_role('table', name='Versions')
                        expect(variants.locator('.rownum')).to_have_count(0)
                        expect(variants.get_by_role('columnheader', name='Source', exact=True)).to_have_count(0)
                        playlists = page.get_by_role('table', name='Playlists containing this song')
                        variant_art = variants.locator('.pl-cover').first.bounding_box()
                        playlist_art = playlists.locator('.pl-cover').first.bounding_box()
                        album_art = table.locator('.album-art-slot').first.bounding_box()
                        assert abs(variant_art['x'] - playlist_art['x']) < 1
                        assert abs(album_art['x'] - playlist_art['x']) < 1
                        for variant in variants.locator('tbody tr').all():
                            art = variant.locator('.pl-cover').bounding_box()
                            heart = variant.locator('.liked-col').bounding_box()
                            assert art['x'] + art['width'] <= heart['x']
                        if recording == 559:
                            labels = variants.locator('.track-variant-variation strong').all_text_contents()
                            assert 'Mixed / YouTube' in labels and 'Mixed / Local' in labels
                            assert all(label in {'Mixed / YouTube', 'Mixed / Local', 'Unmixed / YouTube',
                                                 'Unmixed / Local'} for label in labels)
                            local = variants.locator('tr[data-vid=""]')
                            expect(local.locator('.track-variant-musicbrainz')).to_have_text(
                                '57a4065a-3155-4af5-a5a7-e5d351a23977')
                            expect(variants.locator('tr:not([data-vid=""]) .track-variant-musicbrainz a')).to_have_count(0)
                            assert all(album['year'] for album in albums)
                        ledger, _ = store.tracks.track_play_ledger(recording)
                        expected_days = Counter(datetime.fromtimestamp(item['sort_at'], ZoneInfo('America/Costa_Rica'))
                                                .date().isoformat() for item in ledger)
                        history = page.get_by_role('group', name='Listening history by date', exact=True)
                        expect(history.locator('.track-history-day')).to_have_count(len(expected_days))
                        actual_days = history.locator('.track-history-day').evaluate_all(
                            '(nodes) => Object.fromEntries(nodes.map(node => [node.dataset.day, +node.dataset.count]))')
                        assert actual_days == dict(expected_days)
                        for removed in ('UTC', 'Play time unknown', 'History observation', 'spotify_export', 'takeout'):
                            expect(page.locator('#track-history')).not_to_contain_text(removed)
                        history.scroll_into_view_if_needed()
                        bounds = history.bounding_box()
                        points = history.locator('.track-history-day').evaluate_all('''nodes => nodes.map(node => ({
                            label: node.getAttribute('aria-label'),
                            x: node.querySelector('.track-history-point').getBoundingClientRect().x +
                               node.querySelector('.track-history-point').getBoundingClientRect().width / 2
                        }))''')
                        for fraction in (.2, .5, .8):
                            pointer = bounds['x'] + bounds['width'] * (.06 + .88 * fraction)
                            expected = min(points, key=lambda point: abs(point['x'] - pointer))
                            page.mouse.move(pointer, bounds['y'] + bounds['height'] * .65)
                            expect(page.get_by_role('tooltip')).to_have_text(expected['label'])
                            expect(page.get_by_role('tooltip')).to_have_css('opacity', '1')
                        page.locator('#track-history').screenshot(
                            path=report_file(f'track-history-hover-{recording}-{width}.png'))
                        page.mouse.move(0, 0)
                        expect(page.get_by_role('tooltip')).to_have_css('opacity', '0')
                        day = history.locator('.track-history-day').first
                        day.focus()
                        page.evaluate('window.scrollBy(0, -32)')
                        # Cross the two-second refresh interval while inspecting a real day.
                        page.wait_for_timeout(2200)
                        expect(day).to_be_focused()
                        expect(page.get_by_role('tooltip')).to_have_text(day.get_attribute('aria-label'))
                        expect(page.get_by_role('tooltip')).to_have_css('opacity', '1')
                        page.locator('#track-history').screenshot(
                            path=report_file(f'track-history-keyboard-{recording}-{width}.png'))
                        day.blur()
                        with page.expect_response(lambda response: '/history' in response.url):
                            pass
                        expect(page.get_by_role('tooltip')).to_have_css('opacity', '0')
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                        page.screenshot(path=report_file(f'track-albums-{recording}-{width}.png'), full_page=True)
                        page.locator('#track-history').screenshot(
                            path=report_file(f'track-history-{recording}-{width}.png'))
