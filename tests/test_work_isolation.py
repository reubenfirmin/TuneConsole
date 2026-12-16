"""Readers and coordinator work make progress without a shared request gate."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from yt_playlist.core import sqlite as sqlite3
import threading

import pytest
from threadpoolctl import threadpool_info

from yt_playlist.core.activity import cancellable_work, WorkClosing, work_budget
from yt_playlist.core.db_context import RequestRead
from yt_playlist.core.numerics import limit_native_threads
from yt_playlist.core.worker_coordinator import WorkerCoordinator
from yt_playlist.web.database_reads import DatabaseReadMiddleware


def test_background_sql_and_repeated_request_reads_make_progress(file_backed_store):
    store = file_backed_store
    store.settings.set_setting('isolation_probe', 'committed')
    coordinator = WorkerCoordinator(store)
    entered, release = threading.Event(), threading.Event()

    def calculate():
        with work_budget(5), store.read_view() as reader:
            entered.set()
            assert release.wait(5)
            return reader.conn.execute('''WITH RECURSIVE n(x) AS
                (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<10000)
                SELECT sum(x) FROM n''').fetchone()[0]

    calculation = coordinator.submit(calculate)
    try:
        assert entered.wait(5)
        for _ in range(10):
            with RequestRead(store).entered():
                assert store.settings.get_setting('isolation_probe') == 'committed'
                assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        release.set()
        assert calculation.result(5) == 50005000
    finally:
        release.set()
        coordinator.shutdown()
        assert coordinator.join(5)


def test_background_sql_cancellation_does_not_poison_request_reader(file_backed_store):
    store = file_backed_store
    stop = threading.Event()
    with store.read_view() as reader:
        reader.conn.create_function('stop_query', 0, lambda: (stop.set(), 1)[1])
        with pytest.raises(WorkClosing), cancellable_work(stop.is_set):
            reader.conn.execute('''WITH RECURSIVE n(x) AS
                (VALUES(stop_query()) UNION ALL SELECT x+1 FROM n WHERE x<10000000)
                SELECT sum(x) FROM n''').fetchone()
    with RequestRead(store).entered():
        assert store.conn.execute('SELECT 1').fetchone()[0] == 1


def test_stream_response_releases_reader_before_waiting_for_updates(file_backed_store):
    from yt_playlist.core.db_context import _REQUEST_READ

    store = file_backed_store
    connections = []

    async def app(scope, receive, send):
        connections.append(store.conn)
        store.conn.execute('BEGIN')
        assert store.conn.in_transaction
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        assert _REQUEST_READ.get()._view is None
        assert not connections[0].in_transaction
        connections.append(store.conn)
        assert connections[1] is connections[0]
        await send({'type': 'http.response.body', 'body': b'update', 'more_body': False})
        assert _REQUEST_READ.get()._view is None

    async def send(message):
        pass

    asyncio.run(DatabaseReadMiddleware(app, store)({'type': 'http', 'path': '/events'}, None, send))
    assert not connections[0].in_transaction
    store.conn.close()
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute('SELECT 1')


def test_numerical_limit_applies_to_numpy_and_scipy_in_worker_thread():
    def inspect_limits():
        limit_native_threads()
        return threadpool_info()

    with ThreadPoolExecutor(1) as pool:
        libraries = pool.submit(inspect_limits).result(5)
    assert any(library['user_api'] == 'blas' for library in libraries)
    assert all(library['num_threads'] == 1 for library in libraries)
