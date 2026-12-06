"""Check page-scoped Local details and rendered behavior on a private library."""
from contextlib import closing
import json
import socket
from time import perf_counter

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect
import uvicorn

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.providers import genres
from yt_playlist.repos.catalog_query import playable_source_sql
from yt_playlist.repos.charts import ChartsRepo
from yt_playlist.repos.tracks import TrackRepo
from yt_playlist.web.app import create_app


@pytest.fixture
def local_page_app(monkeypatch):
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    monkeypatch.setattr(genres, 'configure', lambda *args, **kwargs: None)
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, dict, background_work=False)
        yield app, store, evidence


def test_local_page_query_and_request_cost(local_page_app, monkeypatch):
    app, store, evidence = local_page_app
    inventory = sorted(app.state.local_music.local_tracks(), key=lambda row: (
        row['title'].casefold(), row['folder'].casefold(), row['file'].casefold(), row['id']))
    ids = [row['id'] for row in inventory[:100]]
    available = playable_source_sql('s')
    # Compare with the original broad reader, preserving its source choice and
    # shared rating/play rules, independently of the new selected-recording CTEs.
    selection = f'''JOIN (
        SELECT s.id,anchor.local_id,({available}) available,
          ROW_NUMBER() OVER (PARTITION BY anchor.local_id
            ORDER BY ({available}) DESC,s.playback_preferred DESC,s.id) choice
        FROM track_sources anchor JOIN track_sources s ON s.recording_id=anchor.recording_id
        WHERE anchor.local_id IN ({','.join('?' for _ in ids)})
    ) chosen ON chosen.id=t.id AND chosen.choice=1'''
    with store.read_view() as reader:
        expected = reader.charts.repository._tracks_detail(selection, ids,
            occurrence='chosen.local_id', availability='chosen.available')
        actual = reader.charts.registered_album_tracks(ids)
    expected = {row['occurrence_id']: row for row in expected}
    assert {row['requested_local_id']: {key: value for key, value in row.items()
            if key != 'requested_local_id'} for row in actual} == expected
    evidence['equivalent_rows'] = len(actual)

    details, heart_calls = [], []
    original_detail = ChartsRepo._tracks_detail
    original_rating = TrackRepo.recording_rating_status

    def measured_detail(repo, *args, **kwargs):
        statements = []
        repo.conn.set_trace_callback(statements.append)
        started = perf_counter()
        try:
            rows = original_detail(repo, *args, **kwargs)
        finally:
            elapsed = perf_counter() - started
            repo.conn.set_trace_callback(None)
        sql, = [sql for sql in statements if 'rating_observations AS' in sql]
        details.append({'seconds': elapsed, 'rows': len(rows), 'sql': sql,
            'plan': [tuple(row) for row in repo.conn.execute('EXPLAIN QUERY PLAN ' + sql)]})
        return rows

    def measured_rating(repo, *args, **kwargs):
        heart_calls.append(args)
        return original_rating(repo, *args, **kwargs)

    monkeypatch.setattr(ChartsRepo, '_tracks_detail', measured_detail)
    monkeypatch.setattr(TrackRepo, 'recording_rating_status', measured_rating)
    evidence['requests'] = []
    try:
        with TestClient(app, base_url='http://localhost') as client:
            for name, route, params in (
                    ('first', '/library/local', {}), ('warm', '/library/local', {}),
                    ('second_page', '/library/local', {'page': 2}),
                    ('filtered', '/library/local', {'q': 'ticon'}),
                    ('empty', '/library/local', {'q': 'no-such-local-song-2184'}),
                    ('fragment', '/library/local/tracks', {})):
                details.clear()
                heart_calls.clear()
                started = perf_counter()
                response = client.get(route, params=params)
                elapsed = perf_counter() - started
                assert response.status_code == 200
                rows = response.context['rows']
                assert len(rows) <= 100
                assert heart_calls == [], 'Page rendering must not read each heart separately'
                assert len(details) == int(bool(rows))
                if name in ('first', 'warm', 'fragment'):
                    assert [row['id'] for row in rows] == ids
                elif name == 'second_page':
                    assert [row['id'] for row in rows] == [row['id'] for row in inventory[100:200]]
                elif name == 'empty':
                    assert rows == []
                evidence['requests'].append({'name': name, 'seconds': elapsed, 'rows': len(rows),
                    'per_row_heart_queries': len(heart_calls), 'details': details.copy()})
                report_file(f'local-page-{name}.html').write_text(response.text)
            # Time the same captured SQL separately from rendering, queue reads
            # and the reader's album-navigation fallback.
            sql = evidence['requests'][-1]['details'][0]['sql']
            with store.read_view() as reader:
                started = perf_counter()
                rows = reader.conn.execute(sql).fetchall()
                evidence['isolated_query'] = {'seconds': perf_counter() - started, 'rows': len(rows)}
                assert len(rows) == len(ids)
    finally:
        report_file('local-page-query.json').write_text(json.dumps(evidence, indent=2))
    print(json.dumps({'equivalent_rows': evidence['equivalent_rows'],
        'isolated_query': evidence['isolated_query'], 'requests': [
        {**{key: row[key] for key in ('name', 'seconds', 'rows', 'per_row_heart_queries')},
         'detail_seconds': [detail['seconds'] for detail in row['details']]}
        for row in evidence['requests']]}, indent=2))


@pytest.mark.browser
def test_local_page_navigation_pagination_and_heart(local_page_app, page):
    app, store, evidence = local_page_app
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, port=port, log_level='warning'))
        with LiveServer(server, sockets=[sock]):
            base = f'http://127.0.0.1:{port}'
            for width, height in ((1440, 900), (1920, 1080)):
                page.set_viewport_size({'width': width, 'height': height})
                assert page.goto(base + '/privacy').ok
                toggle = page.get_by_role('button', name='Navigation menu')
                if toggle.is_visible():
                    toggle.click()
                local = page.locator('#local-library-link')
                expect(local).to_be_visible()
                page.screenshot(path=report_file(f'local-menu-{width}.png'))
                local.click()
                expect(page.locator('.local-track-table tbody tr')).to_have_count(100)
                page.wait_for_function('!navigation.transition')
                page.evaluate('document.fonts.ready')
                expect(page.locator('main')).to_have_css('opacity', '1')
                page.screenshot(path=report_file(f'local-page-{width}.png'), full_page=True)
                pages = page.get_by_role('navigation', name='Local track pages')
                pages.get_by_role('link', name='Next', exact=True).click()
                expect(page.locator('.local-track-table tbody tr')).to_have_count(5)
                page.wait_for_function('!navigation.transition')
                page.screenshot(path=report_file(f'local-page-two-{width}.png'), full_page=True)
                pages.get_by_role('link', name='Previous', exact=True).click()
                expect(page.locator('.local-track-table tbody tr')).to_have_count(100)
                heart = page.locator('.local-track-table .like-btn').first
                initial = heart.get_attribute('aria-pressed')
                heart.click()
                expect(heart).to_have_attribute('aria-pressed', 'false' if initial == 'true' else 'true')
                page.reload()
                expect(page.locator('.local-track-table .like-btn').first).to_have_attribute(
                    'aria-pressed', 'false' if initial == 'true' else 'true')
                page.screenshot(path=report_file(f'local-heart-{width}.png'))
    report_file('local-page-browser.json').write_text(json.dumps(evidence, indent=2))
