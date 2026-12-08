"""Attribute ordinary navigation on an isolated actual-library instance."""
from contextlib import closing
from contextvars import ContextVar
import cProfile
from functools import wraps
import io
import json
import logging
import pstats
import threading
import time
import traceback

import fastapi.routing as fastapi_routing
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import lock_diagnostics
from yt_playlist.composition import updatecheck
from yt_playlist.composition.store import Store
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.web.app import create_app


def test_actual_home_persists_visit_accounting(monkeypatch, caplog):
    from yt_playlist.core.onboarding_progress import MAIN_PATH

    report = {'controlled': 'Actual Library mixes, explicitly earned access in private workspace'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library workspace')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        report['captured_completion'] = store.onboarding_progress.read()['complete_at']
        # #2138 owns missing progress in the baseline. This tests publication
        # after access is earned, not preservation of installed onboarding.
        store.onboarding_progress.record(time.time(), usable=MAIN_PATH, setup_complete=True)
        store.settings.set_setting('home_format', 'mixes')
        cards = ('wheelhouse', 'explore', 'comfort', 'fresh', 'cards')
        before = {card: store.rec_ledger.card_views(card) for card in cards}
        app = create_app(store, lambda: {}, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            response = client.get('/')
            assert response.status_code == 200
            assert response.context['home_default_panel'] == 'directions'
            assert response.context['home_panel_deferred']
            assert {card: store.rec_ledger.card_views(card) for card in cards} == before
            response = client.get('/?panel=directions&fragment=1')
            assert response.status_code == 200
            report['mixes'] = len(response.context['protos'])
            assert report['mixes'] == 4
            after = {card: store.rec_ledger.card_views(card) for card in cards}
            assert all(after[card] > before[card] for card in cards), (before, after)
        report.update(before=before, after=after, http_status=response.status_code)
        failures = [row.getMessage() for row in caplog.records
                    if row.exc_info and row.name.startswith('yt_playlist')]
        report['background_failures'] = failures
        report_file('home-visit-publication.json').write_text(json.dumps(report, indent=2) + '\n')
        assert not failures, failures


def test_actual_user_write_completes_during_worker_compute(monkeypatch):
    report = {'controlled': 'Actual Library calculation, held compute phase, normal Enrichment toggle'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library workspace')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    entered, release = threading.Event(), threading.Event()
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        original = store.settings.get_setting('enrich_worker_enabled')
        app = create_app(store, lambda: {}, background_work=False)
        work = app.state.ctx.work

        @finalizer
        def restore_setting():
            assert store.conn is store._connection
            with store.conn:
                if original is None:
                    store.conn.execute("DELETE FROM settings WHERE key='enrich_worker_enabled'")
                else:
                    store.conn.execute("UPDATE settings SET value=? WHERE key='enrich_worker_enabled'", (original,))

        def calculate():
            report['library_recordings'] = len(store.rec_query.library_songs())
            assert store.conn is not store._connection
            assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
            entered.set()
            deadline = time.monotonic() + 30
            while not release.wait(.025):
                assert time.monotonic() < deadline, 'HTTP write did not finish during compute'
                work.checkpoint()
            restore_setting()

        with TestClient(app, base_url='http://localhost') as client:
            running = work.start_worker(calculate)
            try:
                assert entered.wait(30)
                started = time.perf_counter()
                response = client.post('/enrich/toggle')
                report['urgent_http_seconds'] = time.perf_counter() - started
                report['http_status'] = response.status_code
                assert response.status_code == 200
                report['saved_enabled'] = store.settings.get_setting('enrich_worker_enabled')
                assert report['saved_enabled'] == ('0' if original in (None, '1') else '1')
                assert not running.done(), 'Write waited until the worker finished'
                assert report['library_recordings'] > 0
                report['write_completed_before_worker_release'] = True
            finally:
                release.set()
                running.result(30)
                report_file('worker-compute-user-write.json').write_text(json.dumps(report, indent=2) + '\n')
        assert store.settings.get_setting('enrich_worker_enabled') == original


@pytest.mark.parametrize('background_work', [False, True], ids=['workers-off', 'workers-on'])
def test_actual_navigation_costs(monkeypatch, caplog, background_work):
    report = {'background_work': background_work, 'requests': []}
    report['profiling_scope'] = 'Workers-off only; active-worker cProfile captured other threads'
    observed_after = time.time()
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library workspace')
    output = report_file(f'navigation-{background_work}.json')
    current = ContextVar('navigation_measurement', default=None)
    profiling = False
    original_record = lock_diagnostics.LockWaitDiagnostics.record

    def record(self, wait, outcome, *, background):
        item = current.get()
        if item is not None and wait >= .01:
            item['lock_waits'].append({'operation': lock_diagnostics._operation.get(),
                'wait': wait, 'outcome': outcome, 'background': background})
        return original_record(self, wait, outcome, background=background)

    monkeypatch.setattr(lock_diagnostics.LockWaitDiagnostics, 'record', record)
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, lambda: {}, background_work=background_work)
        original_worker_run = app.state.ctx.work.executions.run

        def observed_worker_run(job, target, *args, **kwargs):
            try:
                return original_worker_run(job, target, *args, **kwargs)
            except BaseException as exc:
                report.setdefault('worker_exceptions', []).append({
                    'job': str(getattr(job, 'value', job)),
                    'type': type(exc).__name__, 'message': str(exc),
                    'closing_reason': app.state.ctx.work.closing_reason,
                    'enrichment_shutdown': app.state.ctx.enrich_worker._shutdown,
                    'traceback': traceback.format_exc()})
                raise

        monkeypatch.setattr(app.state.ctx.work.executions, 'run', observed_worker_run)
        for name in ('storage_maintenance_status', 'initial_setup_pending',
                     'early_adopter_notice', 'player_tour_dismissed'):
            original = app.state.ctx.templates.env.globals[name]

            def wrap_check(original, name):
                @wraps(original)
                def check(*args, **kwargs):
                    started, cpu = time.perf_counter(), time.thread_time()
                    try:
                        return original(*args, **kwargs)
                    finally:
                        item = current.get()
                        if item is not None:
                            item['shell_checks'].append({'name': name,
                                'seconds': time.perf_counter() - started,
                                'cpu_seconds': time.thread_time() - cpu})
                return check

            app.state.ctx.templates.env.globals[name] = wrap_check(original, name)

        paths = ('/artists', '/charts', '/taste', '/enrich', '/enrich/stats',
                 '/taste/panels/overview', '/charts/listening-data')
        endpoints = {}
        for context in iter_route_contexts(app.routes):
            route = context.original_route
            if not isinstance(route, APIRoute) or route.path not in (*paths, '/taste/panels/{panel}'):
                continue
            original = context.dependant.call

            def wrap_endpoint(original, route_path):
                @wraps(original)
                def endpoint(*args, **kwargs):
                    item = {'route': route_path, 'profiled': profiling,
                            'lock_waits': [], 'shell_checks': []}
                    token = current.set(item)
                    started, cpu = time.perf_counter(), time.thread_time()
                    profile = cProfile.Profile() if profiling else None
                    try:
                        if profile:
                            return profile.runcall(original, *args, **kwargs)
                        return original(*args, **kwargs)
                    finally:
                        item.update(seconds=time.perf_counter() - started,
                                    cpu_seconds=time.thread_time() - cpu)
                        if profile:
                            stream = io.StringIO()
                            pstats.Stats(profile, stream=stream).sort_stats('cumulative').print_stats(45)
                            item['profile'] = stream.getvalue()
                        report['requests'].append(item)
                        current.reset(token)
                        output.write_text(json.dumps(report, indent=2) + '\n')
                return endpoint

            endpoints[original] = wrap_endpoint(original, route.path)

        # Included-route handlers already hold their effective dependency graph.
        # Instrument the actual sync dispatch rather than a newly enumerated
        # RouteContext that may never serve a request.
        original_threadpool = fastapi_routing.run_in_threadpool

        async def measured_threadpool(function, *args, **kwargs):
            return await original_threadpool(endpoints.get(function, function), *args, **kwargs)

        monkeypatch.setattr(fastapi_routing, 'run_in_threadpool', measured_threadpool)

        try:
            with TestClient(app) as client:
                report['setup_complete'] = store.onboarding_progress.read()['setup_complete']
                phases = (False,) if background_work else (False, True)
                for profiling in phases:
                    for requested in paths:
                        started = time.perf_counter()
                        response = client.get(requested, headers={'Accept': 'text/html'})
                        report.setdefault('http', []).append({'path': requested,
                            'profiled': profiling, 'status': response.status_code,
                            'seconds': time.perf_counter() - started,
                            'bytes': len(response.content)})
                        output.write_text(json.dumps(report, indent=2) + '\n')
                        assert response.status_code == 200, (requested, response.status_code)
                assert len(report['requests']) == len(phases) * len(paths), 'Endpoint profiler did not attach'
                report['completed_worker_runs'] = [row for row in app.state.ctx.work.executions.records()
                    if row['started_at'] >= observed_after]
        finally:
            report['worker_runs_after_shutdown'] = [row for row in app.state.ctx.work.executions.records()
                if row['started_at'] >= observed_after]
            report['background_warnings'] = [
                {'logger': row.name, 'message': row.getMessage(),
                 'exception': ''.join(traceback.format_exception(*row.exc_info)) if row.exc_info else ''}
                for row in caplog.records if row.levelno >= logging.WARNING]
            output.write_text(json.dumps(report, indent=2) + '\n')
        # HTTP success must not conceal workers failing the capability cutover.
        capability_errors = [row for row in report['background_warnings']
            if any(message in row['exception'] for message in (
                'Background SQL requires a reader', 'readonly database',
                'Provider work is forbidden inside worker finalize',
                'Worker finalize left an unfinished transaction'))]
        assert not capability_errors, capability_errors
