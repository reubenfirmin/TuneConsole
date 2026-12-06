"""Inspect the Local page against a private copy of the installed library."""

import json
import socket
from contextlib import closing
import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library.playback_sources import entry as playback_entry
from yt_playlist.providers.waterfall import TrackSink
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_actual_library_unmatched_table_hearts(page, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        identities = dict(store.conn.execute(
            "SELECT s.local_id,r.identity_key FROM track_sources s "
            "JOIN recordings r ON r.id=s.recording_id WHERE s.source_type='local'"))
        app = create_app(store, dict, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                observed = []
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    page.goto(f'http://127.0.0.1:{port}/library/local')
                    rows = page.locator('.local-track-table tbody tr')
                    expect(rows.first).to_be_visible()
                    matched = unmatched = 0
                    for index in range(rows.count()):
                        row = rows.nth(index)
                        song = json.loads(row.locator('.song-menu-trigger').get_attribute('data-song'))
                        identified = not identities[song['local_id']].startswith('@local-recording:')
                        expect(row.locator('.like-btn')).to_have_count(int(identified))
                        matched += int(identified)
                        unmatched += int(not identified)
                    assert matched and unmatched, 'Actual library must exercise both match states'
                    expect(page.locator('main')).to_have_css('opacity', '1')
                    page.screenshot(path=report_file(f'local-table-hearts-{width}.png'), full_page=True)
                    observed.append({'width': width, 'matched_hearts': matched, 'unmatched_without_hearts': unmatched})
                report_file('local-table-hearts.json').write_text(json.dumps(observed, indent=2))


def test_actual_library_local_track_navigation(page, monkeypatch):
    from yt_playlist.library.local_music import LocalMusic

    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, dict, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                observations = []
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 720})
                    url = f'http://127.0.0.1:{port}/library/local'
                    assert page.goto(url).ok
                    page.screenshot(path=report_file(f'local-before-navigation-{width}.png'), full_page=True)
                    song = page.locator('.local-track-title a.ptitle').last
                    title = song.inner_text()
                    song.scroll_into_view_if_needed()
                    previous_scroll = page.evaluate('scrollY')
                    assert previous_scroll > 0
                    page.evaluate('window.__actualLocalNavigationDocument = true')
                    opened_at = time.perf_counter()
                    song.click()
                    page.wait_for_function(
                        "location.pathname.startsWith('/track/') && !navigation.transition", timeout=30000)
                    expect(page.locator('.track-detail h1')).to_have_text(title)
                    assert page.evaluate('scrollY') == 0
                    assert page.evaluate('window.__actualLocalNavigationDocument') is True
                    expect(page.locator('.track-detail h1')).to_be_in_viewport()
                    expect(page.locator('main')).to_have_css('opacity', '1')
                    page.screenshot(path=report_file(f'local-to-track-{width}.png'))
                    page.go_back()
                    expect(page).to_have_url(url)
                    expect(song).to_be_visible()
                    page.wait_for_function('at => Math.abs(scrollY - at) <= 2', arg=previous_scroll)
                    observations.append({'width': width, 'title': title, 'local_scroll': previous_scroll,
                                         'restored_scroll': page.evaluate('scrollY'),
                                         'open_and_return_seconds': time.perf_counter() - opened_at,
                                         'same_document': page.evaluate('window.__actualLocalNavigationDocument'),
                                         'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                                         'browser': page.context.browser.version})
                report_file('local-navigation.json').write_text(json.dumps(observations, indent=2))


def test_actual_library_local_table_legibility(page, monkeypatch):
    """Inspect all actual rows with every column fitting without horizontal scrolling."""
    from yt_playlist.library.local_music import LocalMusic

    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, dict, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                observations = []
                for width in (1440, 1024, 1040, 1200, 1920):
                    page.set_viewport_size({'width': width, 'height': 900})
                    assert page.goto(f'http://127.0.0.1:{port}/playlists').ok
                    toggle = page.get_by_role('button', name='Navigation menu', exact=True)
                    if toggle.is_visible():
                        toggle.click()
                        expect(page.locator('#app-navigation-menu')).to_have_css('opacity', '1')
                    local = page.get_by_role('navigation', name='Main navigation').get_by_role('link', name='Local', exact=True)
                    expect(local).to_be_visible()
                    local.click()
                    expect(page.get_by_role('heading', name='Local music', exact=True)).to_be_visible()
                    page.wait_for_function('!navigation.transition')
                    table = page.get_by_role('table', name='All local tracks')
                    card = page.get_by_role('region', name='Track table')
                    page.evaluate('document.fonts.ready')
                    assert card.evaluate('element => element.scrollWidth <= element.clientWidth + 1')
                    assert table.locator('tbody td').evaluate_all('''cells => cells.every(cell => {
                      const bounds = cell.closest('.local-track-card').getBoundingClientRect();
                      const rect = cell.getBoundingClientRect();
                      return rect.left >= bounds.left && rect.right <= bounds.right + 1
                        && cell.scrollWidth <= cell.clientWidth + 1;
                    })''')
                    rows = table.locator('tbody tr')
                    assert rows.count() > 1
                    headers = table.locator('thead th').all_text_contents()
                    assert [value.strip() for value in headers] == [
                        '#', '', '', 'Song', 'Artist', 'Album', 'Year', 'Genre', 'Folder', 'Plays', 'Length', '']
                    layout = table.evaluate('''table => {
                      const headers = [...table.tHead.rows[0].cells];
                      const rows = [...table.tBodies[0].rows];
                      return {
                        offsets: rows.flatMap(row => headers.map((header, index) =>
                          Math.abs(header.getBoundingClientRect().left - row.cells[index].getBoundingClientRect().left))),
                        headerOverflow: headers.some(header => header.scrollWidth > header.clientWidth + 1),
                        brokenNumbers: rows.filter(row => {
                          const range = document.createRange();
                          range.selectNodeContents(row.cells[0].querySelector('.track-cell'));
                          return range.getClientRects().length !== 1;
                        }).map(row => row.cells[0].textContent.trim()),
                        shortFolders: rows.map(row => row.querySelector('.local-track-folder .track-cell'))
                          .filter(cell => cell.textContent.trim().length < 12).map(cell => {
                            const range = document.createRange(); range.selectNodeContents(cell);
                            return {name: cell.textContent.trim(), lines: range.getClientRects().length};
                          }),
                      };
                    }''')
                    assert max(layout['offsets']) <= 2, layout
                    assert not layout['headerOverflow'] and not layout['brokenNumbers'], layout
                    assert layout['shortFolders'] and all(item['lines'] == 1 for item in layout['shortFolders'])
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    expect(page.locator('main')).to_have_css('opacity', '1')
                    page.screenshot(path=report_file(f'local-legibility-{width}.png'), full_page=True)
                    rows.last.scroll_into_view_if_needed()
                    page.screenshot(path=report_file(f'local-legibility-{width}-bottom.png'))
                    row = rows.first
                    row.locator('.col-length').scroll_into_view_if_needed()
                    card = page.get_by_role('region', name='Track table')
                    for column in ('.local-track-folder', '.col-count', '.col-length', '.rowmenu'):
                        cell = row.locator(column).bounding_box()
                        bounds = card.bounding_box()
                        assert bounds['x'] <= cell['x'] and cell['x'] + cell['width'] <= bounds['x'] + bounds['width'] + 1
                    page.screenshot(path=report_file(f'local-legibility-{width}-scrolled.png'))
                    row.get_by_role('button', name='More actions', exact=False).click()
                    edit = page.get_by_role('menuitem', name='Edit Metadata', exact=True)
                    expect(edit).to_be_visible()
                    expect(page.get_by_role('menuitem', name='Remove from playlist')).to_have_count(0)
                    menu = edit.bounding_box()
                    assert menu['x'] >= 0 and menu['x'] + menu['width'] <= width
                    page.screenshot(path=report_file(f'local-legibility-{width}-menu.png'))
                    page.keyboard.press('Escape')
                    observations.append({'width': width, 'rows': rows.count(), 'first_row': row.inner_text(),
                        'layout': {key: value for key, value in layout.items() if key != 'offsets'},
                        'maximum_column_offset': max(layout['offsets']),
                        'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                        'browser': page.context.browser.version})
                report_file('local-legibility.json').write_text(json.dumps(observations, indent=2))


def test_actual_library_local_page(page, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 900})
                response = page.goto(f'http://127.0.0.1:{port}/playlists', timeout=90000)
                assert response.ok
                navigation = page.get_by_role('button', name='Navigation menu', exact=True)
                if navigation.is_visible():
                    navigation.click()
                    expect(page.locator('#app-navigation-menu')).to_have_css('opacity', '1')
                page.get_by_role('navigation', name='Main navigation').get_by_role(
                    'link', name='Local', exact=True).click()
                expect(page.get_by_role('heading', name='Local music', exact=True)).to_be_visible(timeout=30000)
                rows = page.locator('.local-track-table tbody tr')
                expect(rows.nth(11)).to_be_visible(timeout=30000)
                print('LOCAL_FILTERS=' + page.locator('.local-track-filters').inner_text())
                print('LOCAL_FIRST=' + rows.first.inner_text()[:500])
                page.screenshot(path=report_file('local-actual-1440.png'), full_page=True)
                ambiguous = page.locator('.local-track-state[aria-label^="Multiple recording matches"]').first
                if ambiguous.count():
                    ambiguous.click()
                    review = page.locator('#local-recording-review-body')
                    expect(review).to_be_visible()
                    print('LOCAL_AMBIGUOUS=' + review.inner_text()[:1200])
                    print('LOCAL_CANDIDATES=' + str(review.locator('.recording-choice').count()))
                    page.screenshot(path=report_file('local-ambiguous-actual.png'))
                    page.get_by_role('dialog').get_by_role('button', name='Close').click()
                expect(page.locator('.local-track-title .ptitle').filter(has_text='Lay Back')).to_have_text('Lay Back')
                lay_back = rows.filter(has_text='Lay Back')
                lay_back.get_by_role('button', name='More actions', exact=False).click()
                page.get_by_role('menuitem', name='Edit Metadata').click()
                lay_back_dialog = page.get_by_role('dialog', name='Edit Metadata')
                expect(lay_back_dialog.get_by_label('Title', exact=True)).to_have_value('Lay Back')
                lay_back_dialog.get_by_role('button', name='Cancel', exact=True).click()
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 900})
                    for index in (9, 10, 11):
                        lines = rows.nth(index).locator('.local-row-number .track-cell').evaluate('''cell => {
                          const range = document.createRange();
                          range.selectNodeContents(cell);
                          return range.getClientRects().length;
                        }''')
                        assert lines == 1, f'Local row {index + 1} wraps at {width}px'
                    page.screenshot(path=report_file(f'local-actual-{width}-numbers.png'), full_page=True)
                page.set_viewport_size({'width': 1440, 'height': 900})
                rows.first.get_by_role('button', name='More actions', exact=False).click()
                page.get_by_role('menuitem', name='Edit Metadata').click()
                dialog = page.get_by_role('dialog', name='Edit Metadata')
                expect(dialog).to_be_visible()
                first_row = rows.first
                expect(dialog.get_by_label('Title', exact=True)).to_have_value(first_row.locator('.local-track-title .ptitle').inner_text())
                expect(dialog.get_by_label('Artist', exact=True)).to_have_value(first_row.locator('td').nth(4).inner_text())
                expect(dialog.get_by_label('Album', exact=True)).to_have_value(first_row.locator('td').nth(5).inner_text())
                expect(dialog.get_by_label('Year', exact=True)).to_have_value(first_row.locator('td').nth(6).inner_text())
                local_id = json.loads(rows.first.locator('.song-menu-trigger').get_attribute('data-song'))['local_id']
                source = store.conn.execute('SELECT id,recording_id FROM track_sources WHERE local_id=?',
                                            (local_id,)).fetchone()
                attempts = []

                def lookup(current, tracks, _config, progress):
                    track, = tracks
                    attempts.append((track['id'], track['recording_id']))
                    fields, providers, at = {'genre': 'Ambient'}, ('lastfm',), time.time()
                    sink = TrackSink(current, track, providers)
                    sink.capture_result('lookup', 'lastfm', fields, at)
                    sink.log('lookup', 'lastfm', 'genre', 'Ambient')
                    current.enrichment_state.record_enrichment_attempt(track['identity_key'], 'lastfm', fields,
                        video_id=track['video_id'], providers=providers, run_id='lookup', now=at,
                        delivery_id=sink.result_delivery('lastfm'))
                    progress({'type': 'done'})

                monkeypatch.setattr('yt_playlist.providers.waterfall.run_waterfall', lookup)
                dialog.get_by_label('Genre', exact=True).fill('Keep my draft')
                dialog.get_by_role('button', name='Look up genres', exact=True).click()
                expect(dialog.get_by_role('button', name='Ambient lastfm', exact=True)).to_be_visible()
                expect(dialog.get_by_label('Genre', exact=True)).to_have_value('Keep my draft')
                selected = store.tracks.recording_detail(source['recording_id'])
                assert attempts == [(selected['id'], source['recording_id'])]
                report_file('local-genre-lookup.json').write_text(json.dumps({
                    'local_id': local_id, 'source_id': source['id'], 'recording_id': source['recording_id'],
                    'lookup_attempts': attempts, 'draft_preserved': True, 'provider': 'controlled lastfm result'}, indent=2))
                page.screenshot(path=report_file('local-edit-actual.png'))
                dialog.get_by_role('button', name='Cancel', exact=True).click()
                rows.first.get_by_role('button', name='More actions', exact=False).click()
                page.get_by_role('menuitem', name='Edit Metadata').click()
                edited_title = 'A Tu Lado (Review edit)'
                dialog.get_by_label('Title', exact=True).fill(edited_title)
                dialog.get_by_role('button', name='Save changes', exact=True).click()
                expect(dialog).to_be_hidden()
                assert store.tracks.recording_detail(source['recording_id'])['title'] == edited_title
                page.reload()
                edited_row = page.locator('.local-track-table tbody tr').filter(
                    has=page.locator(f'[data-song*="{local_id}"]'))
                expect(edited_row.locator('.local-track-title .ptitle')).to_have_text(edited_title, timeout=30000)
                available = app.state.local_music.catalog['tracks'][local_id]['available']
                saved = store.tracks.recording_detail(source['recording_id'])
                playback = playback_entry(app.state.local_music, {**saved, 'local_id': local_id})
                payload = edited_row.get_attribute('data-mixed-tracks')
                if available:
                    assert json.loads(payload)[0]['title'] == edited_title
                    assert playback is not None and playback['title'] == edited_title
                else:
                    assert payload is None
                    assert playback is None
                report_file('local-edit-playback.json').write_text(json.dumps({
                    'local_id': local_id, 'recording_id': source['recording_id'],
                    'available': available, 'saved_title': edited_title,
                    'playback_entry': playback, 'rendered_playback_data': payload is not None,
                    'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                    'browser': page.context.browser.version}, indent=2))
                page.screenshot(path=report_file('local-edit-saved-actual.png'), full_page=True)
