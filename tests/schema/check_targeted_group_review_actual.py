"""Independent HTTP and overlapping-reader acceptance for #2010."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import ContextVar
import json
from threading import Barrier, Event
from time import perf_counter, time

from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import updatecheck
from yt_playlist.core.activity import WorkClosing, cancellable_work, check_stopping
from yt_playlist.core.read_role import background_reads
from yt_playlist.core.store import Store
from yt_playlist.rec import group_graph, live_group_worker
from yt_playlist.repos import live_group_queries
from yt_playlist.web.app import create_app


def test_actual_http_readiness_and_selection_with_overlapping_growth(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    active_request = ContextVar('review_2010_request', default=None)
    crossings = live_group_queries._group_crossings
    report = {'controlled': ['private snapshot', 'provider replies', 'no audio transport'],
              'requests': [], 'crossings': [], 'grooming': {}}
    destination = report_file('targeted-group-review.json')

    def save():
        destination.write_text(json.dumps(report, indent=2, default=str) + '\n')

    def observe(conn, group_id=None, *, group_ids=None, incident_groups=None):
        label = active_request.get()
        if label is not None:
            assert group_id is not None or group_ids is not None or incident_groups is not None
        started = perf_counter()
        rows = crossings(conn, group_id, group_ids=group_ids, incident_groups=incident_groups)
        report['crossings'].append({'request': label, 'group': group_id,
            'groups': sorted(group_ids) if group_ids is not None else None,
            'frontier': sorted(incident_groups) if incident_groups is not None else None,
            'pairs': len(rows), 'milliseconds': 1000 * (perf_counter() - started)})
        return rows

    monkeypatch.setattr(live_group_queries, '_group_crossings', observe)
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        account = store.accounts.get_master_account().id
        now = time()
        app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: now,
                         background_work=False)
        with TestClient(app, base_url='http://127.0.0.1') as client:
            def request(label, method, route, data=None, barrier=None):
                if barrier is not None:
                    barrier.wait(timeout=15)
                token = active_request.set(label)
                started = perf_counter()
                try:
                    response = getattr(client, method)(route,
                        **({'data': data} if data is not None else {}))
                    row = {'label': label, 'route': route, 'data': data,
                           'status': response.status_code,
                           'milliseconds': 1000 * (perf_counter() - started)}
                    report['requests'].append(row)
                    save()
                    assert response.status_code == 200, row
                    if route.startswith('/home/growth'):
                        state = response.json()
                        row['ready_formats'] = state['ready_formats']
                        row['vibes_ready'] = state['vibes_ready']
                        assert state['ready_formats']['mixes']
                    elif route == '/home/vibes-access':
                        row['allowed'] = response.json()['allowed']
                    elif route == '/taste/panels/profile':
                        landscape = response.context['liked_landscape']
                        row['liked_groups'] = len(landscape['graph']['nodes'])
                        row['liked_edges'] = len(landscape['graph']['edges'])
                        assert row['liked_groups'] and row['liked_edges']
                    else:
                        row['cards'] = [{'group': card.get('group_id'), 'lane': card['lane'],
                            'keys': [track['key'] for track in card['tracks']]}
                            for card in response.context['protos']]
                        assert len(row['cards']) == 4
                        assert all(len(card['keys']) == 12 for card in row['cards'])
                        assert all(len(set(card['keys'])) == 12 for card in row['cards'])
                    save()
                    return row
                finally:
                    active_request.reset(token)

            for label, method, route, data in (
                    ('navigation', 'get', '/home/growth?navigation=true', None),
                    ('full-growth', 'get', '/home/growth', None),
                    ('vibe-access', 'get', '/home/vibes-access', None),
                    ('ordinary-refresh', 'post', '/home/refresh-cards', None),
                    ('uplift', 'post', '/home/vibe', {'vibe': 'uplift'}),
                    ('clear-vibe', 'post', '/home/vibe', {'vibe': ''}),
                    ('taste-profile', 'get', '/taste/panels/profile', None)):
                request(label, method, route, data)

            # The reported installed workload had two simultaneous growth
            # readers. Exercise those with a foreground refresh and actual
            # bounded graph grooming, without imposing a new latency target.
            stop, started, running = Event(), Event(), Event()
            barrier = Barrier(3)
            before = group_graph._cursor(store)
            report['grooming']['before'] = before

            def groom():
                running.set()
                started.set()
                try:
                    when = max(now, before.get('at', 0) + group_graph.GROOM_INTERVAL)
                    with background_reads(), cancellable_work(stop.is_set):
                        return live_group_worker.groom_batch(store, when)
                except WorkClosing:
                    return 'cancelled after HTTP observations'
                finally:
                    running.clear()

            with ThreadPoolExecutor(4) as workers:
                grooming = app.state.ctx.work.start_worker(groom, name='review group grooming')
                try:
                    assert started.wait(5)
                    report['grooming']['running_at_request_submission'] = running.is_set()
                    pending = [
                        workers.submit(request, 'overlap-growth-1', 'get',
                            '/home/growth?navigation=true', None, barrier),
                        workers.submit(request, 'overlap-growth-2', 'get',
                            '/home/growth?navigation=true', None, barrier),
                        workers.submit(request, 'overlap-refresh', 'post',
                            '/home/refresh-cards', None, barrier),
                    ]
                    results = [future.result(timeout=90) for future in pending]
                    assert results[0]['ready_formats'] == results[1]['ready_formats']
                finally:
                    stop.set()
                    report['grooming']['result'] = grooming.result(timeout=30)
                    report['grooming']['after'] = group_graph._cursor(store)
                    save()
