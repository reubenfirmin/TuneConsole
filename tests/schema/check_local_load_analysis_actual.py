"""Measure the existing Local page on a private library; no performance gate."""

from contextlib import closing
import cProfile
import json
import pstats
from time import perf_counter

import pytest
import fastapi.routing as fastapi_routing
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.providers import genres
from yt_playlist.web.app import create_app


def test_actual_local_page_load_analysis(monkeypatch):
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    # Keep the real page, catalog, SQL readers, middleware and templates. This
    # measurement does not need provider calls or a background identification run.
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    monkeypatch.setattr(genres, 'configure', lambda *args, **kwargs: None)
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        evidence['local_sources'] = store.conn.execute(
            "SELECT COUNT(*) FROM track_sources WHERE source_type='local'").fetchone()[0]
        assert evidence['local_sources'] > 0
        started = perf_counter()
        app = create_app(store, dict, background_work=False)
        evidence['create_app_seconds'] = perf_counter() - started
        handlers = {context.dependant.call for context in iter_route_contexts(app.routes)
                    if getattr(context.original_route, 'path', '') == '/library/local'}
        assert handlers
        profile = cProfile.Profile()
        profiling = False
        original_threadpool = fastapi_routing.run_in_threadpool

        async def measured_threadpool(function, *args, **kwargs):
            if profiling and function in handlers:
                return await original_threadpool(profile.runcall, function, *args, **kwargs)
            return await original_threadpool(function, *args, **kwargs)

        monkeypatch.setattr(fastapi_routing, 'run_in_threadpool', measured_threadpool)
        try:
            with TestClient(app, base_url='http://127.0.0.1') as client:
                evidence['requests'] = []
                for name in ('first', 'warm', 'profiled'):
                    profiling = name == 'profiled'
                    started = perf_counter()
                    response = client.get('/library/local')
                    elapsed = perf_counter() - started
                    assert response.status_code == 200
                    assert 'local-track-table' in response.text
                    evidence['requests'].append({'name': name, 'seconds': elapsed,
                        'response_bytes': len(response.content),
                        'visible_rows': len(response.context['rows']),
                        'total_rows': response.context['total']})
                assert profile.getstats(), 'Profiler must measure the actual serving thread'
        finally:
            profile.dump_stats(str(report_file('local-load.prof')))
            stats = pstats.Stats(profile)
            evidence['profile'] = [
                {'file': key[0], 'line': key[1], 'function': key[2],
                 'calls': value[1], 'own_seconds': value[2], 'total_seconds': value[3]}
                for key, value in sorted(stats.stats.items(), key=lambda item: item[1][3], reverse=True)[:60]]
            report_file('local-load.json').write_text(json.dumps(evidence, indent=2))
            print(json.dumps({key: evidence.get(key) for key in
                             ('local_sources', 'create_app_seconds', 'requests', 'profile')}, indent=2))
