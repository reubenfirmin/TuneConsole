"""Inspect the Discovery Albums table in a private actual-library snapshot."""
from contextlib import closing
import json
from socket import socket
from time import perf_counter, time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library.discovery_composition import catalog
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


def test_actual_library_discovery_albums(page, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        started = perf_counter()
        albums = store.discovery.discovery_album_view(time(), gc_days=30)
        elapsed_ms = (perf_counter() - started) * 1000
        assert albums
        assert len({row['album_id'] for row in albums}) == len(albums)
        known = next((row for row in albums if row['song_count'] is not None), None)
        if known is not None:
            positions = store.conn.execute('SELECT o.recording_id FROM albums a '
                'JOIN album_track_occurrences o ON o.tracklist_id=a.current_tracklist_id '
                'WHERE a.id=?', (known['album_id'],)).fetchall()
            assert known['song_count'] == len(positions)
        print(f'DISCOVERY_ALBUMS rows={len(albums)} query_ms={elapsed_ms:.2f} '
              f'known_song_counts={sum(row["song_count"] is not None for row in albums)}')
        pooled = store.discovery.get_discovered_albums()
        have = store.discovery.discovered_source_tokens('album')
        fetched = store.discovery.fetched_albums(row['browse_id'] for row in pooled)
        missing = [row for row in pooled if not row['catalog_fetched']]
        print(f'DISCOVERY_ALBUM_CATALOG missing_captures={len(missing)} '
              f'old_intake_markers={sum(row["browse_id"] in have | fetched for row in missing)}')
        pending = sorted((row for row in pooled
                          if row['browse_id'] not in have | fetched or not row['catalog_fetched']),
                         key=lambda row: row['browse_id'])[:4]
        assert len(pending) == 4
        # This offline snapshot has no browser extension. Exercise real intake
        # and persistence with explicitly controlled provider responses; these
        # advertised totals are not observations of YouTube's live catalog.
        responses = {
            pending[0]['browse_id']: {'title': pending[0]['title'], 'trackCount': 2, 'tracks': [
                {'title': 'Controlled provider song 1'}, {'title': 'Controlled provider song 2'}]},
            pending[1]['browse_id']: {'title': pending[1]['title'], 'trackCount': 17,
                                     'tracks': [{'title': 'Controlled partial song'}], 'continuation': 'more'},
            pending[2]['browse_id']: {'title': pending[2]['title'], 'trackCount': 7},
            pending[3]['browse_id']: {'title': pending[3]['title']},
        }
        client = Mock(spec_set=['get_album'])
        client.get_album.side_effect = responses.__getitem__
        monkeypatch.setattr('yt_playlist.library.discovery_composition.embedding_vectors.build_discovered_content_vectors',
                            Mock())
        library = store.rec_query.library_keys()
        command = catalog(SimpleNamespace(store=store, client_provider=lambda: {1: client}, now_fn=time,
                                          logger=Mock()))
        command.populate(time(), budget=4)
        assert client.get_album.call_count == 4
        refreshed = store.discovery.discovery_album_view(time(), gc_days=30)
        totals = {row['browse_id']: row['song_count'] for row in refreshed}
        expected = {row['browse_id']: count for row, count in zip(pending, (2, 17, 7, None))}
        assert {browse: totals[browse] for browse in expected} == expected
        assert store.rec_query.library_keys() == library
        report_file('discovery-album-backfill.json').write_text(json.dumps({
            'before': [{'browse_id': row['browse_id'], 'song_count': row['song_count']} for row in albums],
            'missing_captures': len(missing), 'controlled_provider_totals': expected,
            'after': [{'browse_id': row['browse_id'], 'song_count': row['song_count']} for row in refreshed],
        }, indent=2))
        print(f'DISCOVERY_ALBUM_BACKFILL controlled_responses=4 totals={list(expected.values())}')
        app = create_app(store, lambda: {}, background_work=False)
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                response = page.goto(f'http://127.0.0.1:{port}/discovery', timeout=90000)
                assert response.ok
                page.get_by_role('button', name=f'Albums ({len(albums)})', exact=True).click()
                table = page.get_by_role('table', name='Discovery albums')
                expect(table.locator('thead th')).to_have_text([
                    '', 'Album', 'Artist', 'Genre', 'Year', 'Songs', 'Found', 'First shown', 'Plays',
                    'Times shown', 'Playlists', 'Removal', ''])
                expect(table.locator('tbody tr.srow')).to_have_count(len(albums))
                if known is not None:
                    row = table.locator(f'tr[data-album-id="{known["album_id"]}"]')
                    expect(row.locator('td').nth(5)).to_have_text(str(known['song_count']))
                    expect(row.locator('td').nth(8)).to_have_text(str(known['plays']))
                    expect(row.locator('td').nth(10)).to_have_text(str(known['playlists']))
                for browse, total in expected.items():
                    album = next(row for row in refreshed if row['browse_id'] == browse)
                    row = table.locator(f'tr[data-album-id="{album["album_id"]}"]')
                    expect(row.locator('td').nth(5)).to_have_text('~' if total is None else str(total))
                assert client.get_album.call_count == 4  # Opening the page is local-only.
                for width in (1440, 1920, 1024):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    assert table.evaluate('table => table.scrollWidth <= table.parentElement.clientWidth')
                    page.screenshot(path=report_file(f'discovery-albums-actual-{width}.png'))
                page.set_viewport_size({'width': 1440, 'height': 1000})
                changed = next(row for row in refreshed if row['browse_id'] == pending[2]['browse_id'])
                table.locator(f'tr[data-album-id="{changed["album_id"]}"]').scroll_into_view_if_needed()
                page.screenshot(path=report_file('discovery-album-controlled-backfill.png'))


def test_actual_library_album_backfill_progresses_past_failures(page, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        pooled = store.discovery.get_discovered_albums()
        have = store.discovery.discovered_source_tokens('album')
        fetched = store.discovery.fetched_albums(row['browse_id'] for row in pooled)
        pending = sorted((row for row in pooled
                          if row['browse_id'] not in have | fetched or not row['catalog_fetched']),
                         key=lambda row: row['browse_id'])
        assert len(pending) >= 5
        blocked = {row['browse_id'] for row in pending[:4]}
        available = pending[4]['browse_id']

        # Controlled provider responses exercise the installed population's
        # scheduling and real persistence. They do not claim live provider totals.
        def response(browse):
            if browse == available:
                return {'title': pending[4]['title'], 'trackCount': 19}
            if browse == pending[0]['browse_id']:
                raise OSError('unavailable')
            return None

        client = Mock(spec_set=['get_album'])
        client.get_album.side_effect = response
        monkeypatch.setattr('yt_playlist.library.discovery_composition.embedding_vectors.build_discovered_content_vectors',
                            Mock())
        ctx = SimpleNamespace(store=store, client_provider=lambda: {1: client}, now_fn=time, logger=Mock())
        library = store.rec_query.library_keys()
        catalog(ctx).populate(time(), budget=4)
        assert {entry.args[0] for entry in client.get_album.call_args_list} == blocked
        catalog(ctx).populate(time(), budget=4)
        assert client.get_album.call_count == 8
        attempts = [entry.args[0] for entry in client.get_album.call_args_list]
        assert available in attempts[4:]
        rows = store.discovery.discovery_album_view(time(), gc_days=30)
        updated = next(row for row in rows if row['browse_id'] == available)
        assert updated['song_count'] == 19
        assert store.rec_query.library_keys() == library
        report_file('discovery-album-fair-backfill.json').write_text(json.dumps({
            'pending': len(pending), 'blocked': sorted(blocked), 'available': available,
            'attempts': attempts, 'controlled_song_count': updated['song_count'],
        }, indent=2))
        app = create_app(store, dict, background_work=False)
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(f'http://127.0.0.1:{port}/discovery')
                page.get_by_role('button', name=f'Albums ({len(rows)})', exact=True).click()
                table = page.get_by_role('table', name='Discovery albums')
                row = table.locator(f'tr[data-album-id="{updated["album_id"]}"]')
                expect(row.locator('td').nth(5)).to_have_text('19')
                row.scroll_into_view_if_needed()
                page.screenshot(path=report_file('discovery-album-fair-backfill.png'))
                assert client.get_album.call_count == 8
