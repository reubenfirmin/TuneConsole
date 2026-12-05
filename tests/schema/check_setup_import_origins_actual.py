"""Inspect import provenance and verify attribution on a private library snapshot."""
from collections import Counter
from contextlib import closing
import json
import sqlite3
import time
import socket

import uvicorn
from playwright.sync_api import expect

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library.takeout import import_takeout, seed_discovery_from_unmatched
from yt_playlist.web.app import create_app


def test_setup_import_artist_origins():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
        rows = conn.execute('''
            SELECT DISTINCT d.artist_id,a.name,o.kind
            FROM discovered_artists d JOIN artists a ON a.id=d.artist_id
            JOIN discovery_artist_sources s ON s.artist_id=d.artist_id
            JOIN discovery_origins o ON o.id=s.origin_id
            WHERE o.kind IN ('spotify_export','spotify_model')
            ORDER BY a.name,o.kind
        ''').fetchall()
        by_artist = {}
        for artist_id, name, kind in rows:
            artist = by_artist.setdefault(artist_id, {'name': name, 'origins': []})
            artist['origins'].append(kind)
        categories = Counter(tuple(sorted(row['origins'])) for row in by_artist.values())
        report['current_artists_counted'] = len(by_artist)
        report['origin_breakdown'] = {' + '.join(kinds): count for kinds, count in categories.items()}
        report['examples'] = {' + '.join(kinds): [row['name'] for row in by_artist.values()
                              if tuple(sorted(row['origins'])) == kinds][:8]
                              for kinds in categories}
        report['all_current_discovery_artists'] = conn.execute(
            'SELECT COUNT(*) FROM discovered_artists').fetchone()[0]
        report['spotify_origin_counted'] = conn.execute('''
            SELECT COUNT(DISTINCT d.artist_id) FROM discovered_artists d
            JOIN discovery_artist_sources s ON s.artist_id=d.artist_id
            JOIN discovery_origins o ON o.id=s.origin_id
            WHERE o.kind IN ('spotify_export','spotify_model')
        ''').fetchone()[0]
    report_file('setup-import-artist-origins.json').write_text(json.dumps(report, indent=2) + '\n')
    assert report['current_artists_counted'] == report['spotify_origin_counted']
    assert sum(categories.values()) == report['current_artists_counted']


def test_takeout_attribution_upgrade_and_repeat_import():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
        origin_columns = [r[1] for r in conn.execute('PRAGMA table_info(discovery_origins)')]
        old_origins = conn.execute('SELECT * FROM discovery_origins ORDER BY id').fetchall()
        old_sources = conn.execute('SELECT * FROM discovery_artist_sources ORDER BY artist_id,origin_id').fetchall()
        old_events = conn.execute('SELECT COUNT(*) FROM play_events').fetchone()[0]
        shared_artist = conn.execute(
            'SELECT a.name FROM discovery_artist_sources s JOIN artists a ON a.id=s.artist_id '
            'JOIN discovery_origins o ON o.id=s.origin_id '
            "WHERE o.kind='spotify_export' ORDER BY a.id LIMIT 1").fetchone()[0]
        direct_spotify = conn.execute(
            'SELECT COUNT(DISTINCT s.artist_id) FROM discovery_artist_sources s '
            "JOIN discovery_origins o ON o.id=s.origin_id WHERE o.kind='spotify_export'").fetchone()[0]
        old_fk = conn.execute('PRAGMA foreign_key_check').fetchall()
    store = Store(path)
    with closing(store.conn):
        start = time.perf_counter()
        store.init_schema()
        report['upgrade_ms'] = (time.perf_counter() - start) * 1000
        columns = ','.join(origin_columns)
        assert [tuple(r) for r in store.conn.execute(f'SELECT {columns} FROM discovery_origins ORDER BY id')] == old_origins
        assert [tuple(r) for r in store.conn.execute(
            'SELECT * FROM discovery_artist_sources ORDER BY artist_id,origin_id')] == old_sources
        assert store.history.spotify_history_stats()['artists'] == direct_spotify
        assert store.history.takeout_history_stats()['artists'] is None
        report.update(preserved_origins=len(old_origins), preserved_artist_sources=len(old_sources),
                      direct_spotify_artists=direct_spotify, historical_takeout_artists=None)
        # Controlled import against the private snapshot: use a real existing
        # Spotify artist, but a deliberately unmatched title and video ID.
        raw = json.dumps([{
            'header': 'YouTube Music', 'title': 'Watched Attribution verification track',
            'titleUrl': 'https://music.youtube.com/watch?v=takeout-attribution-check',
            'subtitles': [{'name': shared_artist + ' - Topic'}],
            'time': f'2026-11-0{day}T10:00:00Z',
        } for day in (1, 2, 3)])
        for _ in range(2):
            imported = import_takeout(store, raw)
            assert imported['unmatched_artists'] == {shared_artist: 3}
            seed_discovery_from_unmatched(store, imported['unmatched_artists'], time.time(),
                                          import_id=imported['import_id'])
            assert store.history.takeout_history_stats()['artists'] == 1
            assert store.history.spotify_history_stats()['artists'] == direct_spotify
        assert store.conn.execute('SELECT COUNT(*) FROM play_events').fetchone()[0] == old_events
        assert [tuple(r) for r in store.conn.execute('PRAGMA foreign_key_check')] == old_fk
        report.update(controlled_repeat_import_artists=1, listening_events_preserved=old_events,
                      foreign_key_violations_before=len(old_fk), foreign_key_violations_after=len(old_fk))
    report_file('setup-import-attribution-upgrade.json').write_text(json.dumps(report, indent=2) + '\n')


@pytest.mark.browser
def test_setup_import_summary_on_actual_library(page, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        spotify = store.history.spotify_history_stats()
        takeout = store.history.takeout_history_stats()
        app = create_app(store, lambda: {}, background_work=False)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(
                app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[listener]):
                for width in (1440, 1024):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    response = page.goto(f'http://127.0.0.1:{port}/setup?tab=import', timeout=90000)
                    assert response.ok
                    table = page.get_by_role('table', name='Previous imports')
                    expect(table).to_be_visible()
                    expect(table.get_by_role('columnheader')).to_have_text([
                        'Source', 'Listening history', 'Artists from history', 'Last import', 'Transfer'])
                    spotify_row = table.get_by_role('row').filter(has_text='Spotify listening history')
                    takeout_row = table.get_by_role('row').filter(has_text='YouTube listening history')
                    expect(spotify_row.locator('td').first).to_have_text(f"{spotify['events']:,}")
                    expect(spotify_row.locator('td').nth(1)).to_have_text(f"{spotify['artists']:,}")
                    expect(takeout_row.locator('td').first).to_have_text(f"{takeout['events']:,}")
                    expect(takeout_row.locator('td').nth(1)).to_have_text('—')
                    expect(table).not_to_contain_text('matched plays')
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.screenshot(path=report_file(f'setup-import-actual-{width}.png'), full_page=True)
