"""Separate Worker jobs calculations from shared rendering on a private library."""
from contextlib import closing
import cProfile
from functools import wraps
import json
import pstats
from threading import local
from time import perf_counter, thread_time

import fastapi.routing as fastapi_routing
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.controllers.worker_executions import WorkerExecutions
from yt_playlist.core import updatecheck
from yt_playlist.core.storage_maintenance import StorageMaintenance
from yt_playlist.core.store import Store
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.providers import genres
from yt_playlist.repos.rec_proposals import RecProposalsRepo
from yt_playlist.web.app import create_app
from yt_playlist.web.routes import model_admin


@pytest.mark.parametrize('background_work', [False, True])
def test_actual_worker_audit_load_analysis(monkeypatch, tmp_path, background_work):
    evidence = {'scope': 'Private actual library; private diagnostic history; no audio',
                'background_work': background_work, 'requests': [], 'handlers': []}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed private actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    monkeypatch.setattr(genres, 'configure', lambda *args, **kwargs: None)
    store = Store(path)
    output = report_file('worker-audit-load-analysis.json')
    with closing(store.conn):
        store.init_schema()
        clients = {account.id: FakeClient() for account in store.accounts.get_accounts()}
        original = fastapi_routing.run_in_threadpool
        active, profiling = None, False
        serving = local()

        def time_part(owner, name, label):
            function = getattr(owner, name)

            @wraps(function)
            def timed(*args, **kwargs):
                parts = getattr(serving, 'parts', None)
                if parts is None:
                    return function(*args, **kwargs)
                started, cpu = perf_counter(), thread_time()
                try:
                    return function(*args, **kwargs)
                finally:
                    parts.append({'part': label, 'seconds': perf_counter() - started,
                                  'cpu_seconds': thread_time() - cpu})

            monkeypatch.setattr(owner, name, timed)

        time_part(WorkerExecutions, 'audit_records', 'audit records')
        time_part(WorkerExecutions, 'timings', 'audit phases')
        time_part(model_admin, 'worker_audit_page', 'audit aggregation')
        time_part(LocalMusic, 'has_folders', 'shared Local folders')
        time_part(StorageMaintenance, 'status', 'shared storage status')
        time_part(RecProposalsRepo, 'has_proposals', 'shared preparation status')

        app = create_app(store, lambda: clients, background_work=background_work)
        # The comparison deliberately has no installed retained history. Slow
        # shared rendering here cannot be attributed to scanning that history.
        from yt_playlist.core.worker_ledger import WorkerLedger
        app.state.ctx.work.executions.ledger = WorkerLedger(tmp_path / 'diagnostics')
        handlers = {context.dependant.call for context in iter_route_contexts(app.routes)
                    if getattr(context.original_route, 'path', '') in ('/worker-audit', '/model-admin')}
        assert len(handlers) == 2

        async def measured(function, *args, **kwargs):
            if function not in handlers or active is None:
                return await original(function, *args, **kwargs)

            def run():
                profile = cProfile.Profile() if profiling else None
                parts = []
                serving.parts = parts
                started, cpu = perf_counter(), thread_time()
                try:
                    return profile.runcall(function, *args, **kwargs) if profile else function(*args, **kwargs)
                finally:
                    row = {'path': active, 'profiled': profiling,
                           'seconds': perf_counter() - started, 'cpu_seconds': thread_time() - cpu,
                           'parts': parts}
                    del serving.parts
                    if profile:
                        profile.dump_stats(str(report_file('worker-audit-load.prof')))
                        row['profile'] = [
                            {'file': key[0], 'line': key[1], 'function': key[2],
                             'calls': value[1], 'own_seconds': value[2], 'total_seconds': value[3]}
                            for key, value in sorted(pstats.Stats(profile).stats.items(),
                                                     key=lambda pair: pair[1][3], reverse=True)[:70]]
                    evidence['handlers'].append(row)

            return await original(run)

        monkeypatch.setattr(fastapi_routing, 'run_in_threadpool', measured)
        try:
            with TestClient(app, base_url='http://127.0.0.1') as client:
                for active, profiling in (('/worker-audit', False), ('/worker-audit', False),
                                          ('/model-admin', False), ('/worker-audit', True)):
                    started = perf_counter()
                    response = client.get(active)
                    row = {'path': active, 'profiled': profiling,
                           'seconds': perf_counter() - started, 'status': response.status_code,
                           'bytes': len(response.content), 'active_jobs': app.state.ctx.work.active}
                    evidence['requests'].append(row)
                    print(json.dumps(row), flush=True)
                    output.write_text(json.dumps(evidence, indent=2))
                    assert response.status_code == 200
                    if active == '/worker-audit':
                        assert 'data-worker-job=' in response.text
                        assert 'Worker jobs' in response.text
            assert len(evidence['handlers']) == 4
            assert all(any(part['part'] == 'shared Local folders' for part in row['parts'])
                       for row in evidence['handlers'])
        finally:
            output.write_text(json.dumps(evidence, indent=2))
