"""Inspect the track relationship presentation on a private actual-library copy."""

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


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('title_pattern,artist_pattern,capture', [
    ('Paris 1985', '%Lecomte%', 'paris'),
    ('Atacama%', '%', 'atacama'),
])
def test_paris_versions_layout(page, monkeypatch, title_pattern, artist_pattern, capture):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        recording = store.conn.execute('''
            SELECT recording_id FROM catalog_tracks
            WHERE title LIKE ? AND artist LIKE ? AND recording_id IS NOT NULL
            GROUP BY recording_id ORDER BY count(*) DESC,recording_id LIMIT 1
        ''', (title_pattern, artist_pattern)).fetchone()
        assert recording is not None
        track = store.tracks.recording_detail(recording['recording_id'])
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port,
                                                 log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                facts = {'recording': track['recording_id'], 'title': track['title'],
                         'artist': track['artist'], 'playlists': track['playlists'], 'layouts': {}}
                for width in (1024, 1440, 1920):
                    page.set_viewport_size({'width': width, 'height': 1080})
                    response = page.goto(f'http://127.0.0.1:{port}/track/recording/{track["recording_id"]}')
                    assert response.ok
                    expect(page.get_by_role('heading', name=track['title'], exact=True)).to_be_visible()
                    versions = page.get_by_role('table', name='Versions', exact=True)
                    expect(versions).to_be_visible()
                    if track['playlists']:
                        expect(page.get_by_role('table', name='Playlists containing this song')).to_be_visible()
                    else:
                        expect(page.locator('[aria-labelledby="track-playlists-title"]')).to_have_count(0)
                    row = versions.locator('tbody tr').first
                    art = row.locator('.entity-thumbnail.art-track').bounding_box()
                    assert art['width'] == pytest.approx(48, abs=1)
                    assert art['width'] / art['height'] == pytest.approx(1, abs=.01)
                    centers = row.locator('.entity-thumbnail, .like-btn, .ptitle, [data-artist-credit], .track-variant-variation > a, .num.mono > .track-cell, .song-menu-trigger').evaluate_all('''nodes => nodes.map(node => {
                        const rect = node.getBoundingClientRect(); return rect.y + rect.height / 2;
                    })''')
                    assert max(centers) - min(centers) < 2, centers
                    for section in page.locator('.track-detail-section').all():
                        expect(section).to_have_css('border-top-width', '0px')
                    for card in page.locator('.track-detail .library-table-card').all():
                        expect(card).to_have_css('border-top-width', '0px')
                        expect(card).to_have_css('border-bottom-width', '0px')
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    facts['layouts'][width] = {'art': art, 'centers': centers,
                        'credit': row.locator('[data-artist-credit]').inner_text(),
                        'stylesheet': page.locator('link[rel="stylesheet"]').first.get_attribute('href')}
                    for thumbnail in versions.locator('.entity-thumbnail.art-track').all():
                        box = thumbnail.bounding_box()
                        assert box['width'] == pytest.approx(box['height'], abs=1)
                    page.screenshot(path=report_file(f'{capture}-versions-{width}.png'), full_page=True)
                    if capture == 'atacama':
                        page.goto(f'http://127.0.0.1:{port}/library/local')
                        local = page.get_by_role('table', name='All local tracks', exact=True)
                        expect(local).to_be_visible()
                        thumbnails = local.locator('.entity-thumbnail.art-track')
                        assert thumbnails.count() > 0
                        boxes = [thumbnail.bounding_box() for thumbnail in thumbnails.all()]
                        assert all(box['width'] > 0 and abs(box['width'] - box['height']) < 1
                                   for box in boxes)
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                        facts['layouts'][width]['local_artwork'] = boxes
                        page.screenshot(path=report_file(f'local-tracks-square-{width}.png'), full_page=True)
                report_file(f'{capture}-versions-facts.json').write_text(json.dumps(facts, indent=2))


def test_spells_relationships_use_existing_metadata(page, monkeypatch):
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
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port,
                                                    log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 900})
                    response = page.goto(f'http://127.0.0.1:{port}/track/recording/367', timeout=90000)
                    assert response.ok
                    expect(page.get_by_role('heading', name='Spells', exact=True)).to_be_visible()
                    variants = page.get_by_role('table', name='Versions')
                    expect(variants).to_be_visible()
                    assert variants.locator('tbody tr').count() >= 1
                    expect(variants.locator('.track-variant-variation').first).to_contain_text('YouTube')
                    expect(page.get_by_role('heading', name='Playlists', exact=True)).to_be_visible()
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.screenshot(path=report_file(f'spells-relationships-{width}.png'), full_page=True)
                    print(f'VARIANTS_{width}={variants.locator("tbody tr").count()}')

                    response = page.goto(f'http://127.0.0.1:{port}/track/recording/559', timeout=90000)
                    assert response.ok
                    expect(page.get_by_role('heading', name='Rust (Mixed)', exact=True)).to_be_visible()
                    rust = page.get_by_role('table', name='Versions')
                    report_file(f'rust-current-sources-{width}.json').write_text(json.dumps({
                        'sources': store.tracks.recording_variant_inputs((559,)),
                        'rows': rust.locator('tbody tr').all_text_contents(),
                    }, indent=2))
                    page.screenshot(path=report_file(f'rust-current-versions-{width}.png'), full_page=True)
                    expect(rust.locator('tbody tr')).to_have_count(3)
                    expect(rust.locator('tr.track-variant-group-start')).to_have_count(2)
                    expect(rust.locator('.rownum')).to_have_count(0)
                    expect(rust.locator('.track-variant-variation strong')).to_have_text([
                        'Mixed / YouTube', 'Mixed / Local', 'Unmixed / YouTube'])
                    local = rust.locator('.track-variant-variation').filter(has_text='Local')
                    expect(local).to_have_count(1)
                    expect(local.locator('[title$="04 - Rust (Mixed) [MFkfLDm4OMg].mp3"]')).to_have_count(1)
                    expect(local.get_by_text('Unavailable')).to_have_count(0)
                    expect(rust.locator('.track-variant-musicbrainz a[href^="https://musicbrainz.org/recording/"]')).to_have_count(1)
                    expect(rust.locator('.mb-year')).to_have_text(['2025', '2025', '2025'])
                    expect(rust.locator('.track-plays')).to_have_text(['13', '13', '13'])
                    expect(page.get_by_text('Version details and corrections')).to_have_count(0)
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.screenshot(path=report_file(f'rust-variants-{width}.png'), full_page=True)


def test_existing_local_youtube_link_can_be_unlinked_and_undone(page, monkeypatch):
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
            base = f'http://127.0.0.1:{sock.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=sock.getsockname()[1],
                                                    log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                video = 'MFkfLDm4OMg'
                recording = store.tracks.recording_for_source(video)
                local = next(row for row in store.tracks.recording_variant_inputs((recording,))['sources']
                             if row['source_type'] == 'local')
                identity = local['local_id']
                assert store.tracks.recording_for_source(identity) == recording
                before = app.state.local_music.snapshot['files'][identity]
                raw_listens = [tuple(row) for row in store.conn.execute('''
                    SELECT id,raw_identity_key,video_id,played_at,local_recording_reference,local_entry_id,
                           audible_s,local_completed_at FROM play_events ORDER BY id''')]
                source_pins = [tuple(row) for row in store.conn.execute(
                    'SELECT id,track_source_id FROM playlist_items WHERE track_source_id IS NOT NULL ORDER BY id')]
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.goto(f'{base}/track/recording/{recording}')
                variants = page.get_by_role('table', name='Versions')
                initial_rows = variants.locator('tbody tr').count()
                expect(variants.get_by_role('button', name='Unlink', exact=True)).to_have_count(0)
                variants.locator('.song-menu-trigger[data-song-context*="source_link"]').click()
                menu = page.get_by_role('menu', name='Song actions')
                expect(menu.get_by_role('menuitem', name='Unlink', exact=True)).to_be_visible()
                page.screenshot(path=report_file('rust-unlink-before.png'), full_page=True)
                with page.expect_response(lambda response: response.request.method == 'POST'
                                          and '/source/' in response.url) as changed:
                    menu.get_by_role('menuitem', name='Unlink', exact=True).click()
                response = changed.value
                report_file('rust-unlink-response.html').write_text(response.text())
                report_file('rust-unlink-response.json').write_text(json.dumps({
                    'url': response.url, 'status': response.status,
                    'local_recording': store.tracks.recording_for_source(identity),
                    'youtube_recording': store.tracks.recording_for_source(video),
                    'original_recording': recording,
                }, indent=2))
                expect(variants.locator('tbody tr')).to_have_count(initial_rows - 1)
                separate = store.tracks.recording_for_source(identity)
                assert separate != store.tracks.recording_for_source(video)
                assert app.state.local_music.snapshot['files'][identity].get('identification') == before.get('identification')
                page.screenshot(path=report_file('rust-unlink-after.png'), full_page=True)
                if variants.locator('.song-menu-trigger[data-song-context*="source_link"]').count() == 0:
                    page.goto(f'{base}/track/{identity}')
                variants.locator('.song-menu-trigger[data-song-context*="source_link"]').click()
                with page.expect_response(lambda response: response.request.method == 'POST'
                                          and '/source/' in response.url) as restored:
                    menu.get_by_role('menuitem', name='Undo unlink', exact=True).click()
                response = restored.value
                report_file('rust-undo-response.html').write_text(response.text())
                expect(variants.locator('tbody tr')).to_have_count(initial_rows)
                assert store.tracks.recording_for_source(identity) == store.tracks.recording_for_source(video)
                assert raw_listens == [tuple(row) for row in store.conn.execute('''
                    SELECT id,raw_identity_key,video_id,played_at,local_recording_reference,local_entry_id,
                           audible_s,local_completed_at FROM play_events ORDER BY id''')]
                assert source_pins == [tuple(row) for row in store.conn.execute(
                    'SELECT id,track_source_id FROM playlist_items WHERE track_source_id IS NOT NULL ORDER BY id')]
                assert app.state.local_music.snapshot['files'][identity].get('identification') == before.get('identification')
                report_file('rust-unlink-facts.json').write_text(json.dumps({
                    'original_recording': recording, 'local_id': identity,
                    'separate_recording': separate,
                    'restored_recording': store.tracks.recording_for_source(video),
                    'raw_listens': len(raw_listens), 'source_pins': len(source_pins),
                    'identification_unchanged': True, 'undo_restored': True,
                }, indent=2))


