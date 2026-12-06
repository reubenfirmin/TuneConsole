"""Attribute reported ordinary-navigation delays without a timing gate."""

from contextlib import closing
import cProfile
from html.parser import HTMLParser
import json
import pstats
import sys
import threading
import traceback
from time import perf_counter, thread_time, process_time

import fastapi.routing as fastapi_routing
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.providers import genres
from yt_playlist.web.app import create_app


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.current = [dict(attrs).get('href', ''), '']

    def handle_data(self, data):
        if self.current is not None:
            self.current[1] += data

    def handle_endtag(self, tag):
        if tag == 'a' and self.current is not None:
            self.links.append(self.current)
            self.current = None


def test_actual_ordinary_navigation_analysis(monkeypatch):
    evidence = {'scope': 'Private actual library; periodic workers disabled; no audio',
                'requests': [], 'endpoint_calls': []}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed private actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    monkeypatch.setattr(genres, 'configure', lambda *args, **kwargs: None)
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        from collections import Counter
        evidence['journal_kinds'] = dict(Counter(path.name[21:].split('-', 1)[0]
            for path in store.playback_feedback.queue.file.records.glob('*.json')))
        clients = {account.id: FakeClient() for account in store.accounts.get_accounts()}
        started = perf_counter()
        app = create_app(store, lambda: clients, background_work=False)
        evidence['create_app_seconds'] = perf_counter() - started
        paths = {'/playlists', '/playlist/{pid}', '/albums', '/artists', '/album', '/artist'}
        handlers = {context.dependant.call for context in iter_route_contexts(app.routes)
                    if getattr(context.original_route, 'path', '') in paths}
        assert handlers
        original_threadpool = fastapi_routing.run_in_threadpool
        active = None
        profiling = False

        async def measured_threadpool(function, *args, **kwargs):
            if function not in handlers or active is None:
                return await original_threadpool(function, *args, **kwargs)

            def measured():
                profile = cProfile.Profile() if profiling else None
                started, cpu, process_cpu = perf_counter(), thread_time(), process_time()
                thread = threading.get_ident()
                def stalled():
                    frame = sys._current_frames().get(thread)
                    if frame is not None:
                        evidence.setdefault('stalls', []).append({'path': active,
                            'stack': traceback.format_stack(frame),
                            'threads': {str(ident): traceback.format_stack(other)[-16:]
                                for ident, other in sys._current_frames().items() if ident != thread}})
                timer = threading.Timer(1, stalled)
                timer.start()
                try:
                    return (profile.runcall(function, *args, **kwargs) if profile
                            else function(*args, **kwargs))
                finally:
                    timer.cancel()
                    item = {'path': active, 'profiled': profiling,
                            'seconds': perf_counter() - started,
                            'cpu_seconds': thread_time() - cpu,
                            'process_cpu_seconds': process_time() - process_cpu}
                    if profile:
                        name = active.replace('/', '_').replace('?', '_').replace('&', '_')
                        profile.dump_stats(str(report_file(name + '.prof')))
                        item['profile'] = [
                            {'file': key[0], 'line': key[1], 'function': key[2],
                             'calls': value[1], 'own_seconds': value[2], 'total_seconds': value[3]}
                            for key, value in sorted(pstats.Stats(profile).stats.items(),
                                                     key=lambda pair: pair[1][3], reverse=True)[:65]]
                    evidence['endpoint_calls'].append(item)

            return await original_threadpool(measured)

        monkeypatch.setattr(fastapi_routing, 'run_in_threadpool', measured_threadpool)
        output = report_file('ordinary-navigation-analysis.json')

        def request(client, path):
            nonlocal active
            active = path
            started = perf_counter()
            try:
                response = client.get(path)
                evidence['requests'].append({'path': path, 'profiled': profiling,
                    'seconds': perf_counter() - started, 'status': response.status_code,
                    'response_bytes': len(response.content)})
                print(json.dumps(evidence['requests'][-1]), flush=True)
                assert response.status_code == 200
                assert 'main' in response.text
                return response
            finally:
                active = None
                output.write_text(json.dumps(evidence, indent=2))

        with TestClient(app, base_url='http://127.0.0.1') as client:
            request(client, '/playlists')
            for pid, title in ((497, 'Part Three'), (461, 'Drum and Bass 2025')):
                response = request(client, f'/playlist/{pid}')
                assert response.context['pl'].title == title
                evidence.setdefault('playlist_rows', {})[pid] = len(response.context['tracks'])
            albums = request(client, '/albums')
            links = Links()
            links.feed(albums.text)
            album = next(href for href, text in links.links
                         if href.startswith('/album?') and 'Lost In The Dream' in text)
            request(client, album)
            artists = request(client, '/artists')
            links = Links()
            links.feed(artists.text)
            artist = next(href for href, text in links.links
                          if href.startswith('/artist?') and text.strip() == 'Shpongle')
            request(client, artist)
            evidence['detail_links'] = {'album': album, 'artist': artist}
            profiling = True
            for route in ('/playlists', '/playlist/497', '/playlist/461', '/albums', album,
                          '/artists', artist):
                request(client, route)
            from yt_playlist.repos.charts import _playlist_session_ctes
            with store.read_view() as reader:
                evidence['playlist_session_plan'] = [tuple(row) for row in reader.conn.execute(
                    'EXPLAIN QUERY PLAN ' + _playlist_session_ctes() +
                    ' SELECT pid,MAX(at),SUM(session_start) FROM marked WHERE pid IS NOT NULL GROUP BY pid',
                    {'gap_seconds': 1800})]
                evidence['table_counts'] = {table: reader.conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                    for table in ('play_events', 'player_events', 'track_sources', 'listening_observation_subjects')}
        assert len(evidence['requests']) == 14
        assert len(evidence['endpoint_calls']) == 12, 'Sync endpoints are profiled; album uses async acquisition'
        output.write_text(json.dumps(evidence, indent=2))
