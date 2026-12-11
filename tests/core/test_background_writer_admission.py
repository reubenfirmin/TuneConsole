"""Real background entry points leave serving reads available under WAL contention."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from yt_playlist.core.activity import Activity, cancellable_work, WorkClosing
from yt_playlist.core.read_role import background_reads
from yt_playlist.core.worker_coordinator import finalize
from yt_playlist.repos import provider_frontiers
from yt_playlist.core import db_writes
from yt_playlist.rec import group_roots


ORIGINAL = {'deezer': {'fingerprint': 'original', 'status': 'available'}}
CHANGED = {'deezer': {'fingerprint': 'changed', 'status': 'available'}}
OPERATIONS = ['provider-unchanged', 'provider-changed', 'recommendation-empty',
              'recommendation-write', 'recommendation-retirement', 'snapshot']


@pytest.fixture
def database(file_backed_store):
    file_backed_store.enrichment_state.reconcile_provider_configuration(ORIGINAL)
    return file_backed_store


def publish_result(snapshot, value):
    # Exercise the snapshot publisher's writer reservation with prepared SQL.
    # SettingsRepo.publish_values owns a separate transaction and cannot join it.
    def write():
        assert snapshot.source.conn.in_transaction
        snapshot.source.conn.execute('INSERT INTO settings(key,value) VALUES (?,?)', ('result', value))
    return snapshot.publish(write)


def operation(store, kind, stack):
    if kind.startswith('provider'):
        configuration = ORIGINAL if kind.endswith('unchanged') else CHANGED
        return lambda: store.enrichment_state.reconcile_provider_configuration(configuration)
    if kind == 'snapshot':
        snapshot = stack.enter_context(store.read_snapshot())
        snapshot.store.settings.get_setting('input')
        return lambda: publish_result(snapshot, 'published')
    if kind == 'recommendation-retirement':
        return store.recommendations.cleanup_pools
    def write():
        with group_roots.writer(store) as conn:
            if kind == 'recommendation-write':
                conn.execute("INSERT INTO settings VALUES ('result','published')")
    return lambda: finalize(write)


@pytest.mark.parametrize('kind', OPERATIONS)
def test_contended_background_entry_point_leaves_foreground_available(database, kind, record_property):
    store = database
    attempted = threading.Event()
    completed = threading.Event()
    results = []
    store.conn.set_trace_callback(lambda sql: attempted.set() if sql == 'BEGIN IMMEDIATE' else None)
    original_timeout = store.conn.execute('PRAGMA busy_timeout').fetchone()[0]
    with ExitStack() as stack:
        run = operation(store, kind, stack)
        blocker = stack.enter_context(closing(sqlite3.connect(store._db_path)))
        blocker.execute('BEGIN IMMEDIATE')
        def background():
            with background_reads():
                result = run()
            results.append(result)
            work.coordinator.cancel('contended publication')
            completed.set()
            return result
        work = Activity()
        work.coordinator.writer = store
        with ExitStack() as runner:
            runner.callback(work.coordinator.join, 5)
            runner.callback(work.coordinator.shutdown)
            # A failed finalizer releases the writer promptly. The existing
            # periodic scheduler owns the next attempt, not the SQL callback.
            pending = work.schedule('contended publication', background, interval=.05)
            deadline = time.monotonic() + 2
            while not attempted.is_set() and not pending.done() and time.monotonic() < deadline:
                time.sleep(.001)
            latencies = []
            try:
                assert attempted.is_set() or pending.done()
                if kind == 'provider-unchanged':
                    pending.result(timeout=3)
                else:
                    with pytest.raises(sqlite3.OperationalError) as failure:
                        pending.result(timeout=3)
                    assert failure.value.sqlite_errorcode & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                    assert attempted.is_set() and not completed.is_set()
                with store.read_view() as reader:
                    assert reader.settings.get_setting('result') is None
                    assert reader.conn.execute('SELECT fingerprint FROM enrichment_provider_config').fetchone()[0] == 'original'
                for _ in range(8):
                    started = time.monotonic()
                    with store.read_view() as reader:
                        assert reader.conn.execute('SELECT 1').fetchone()[0] == 1
                    latencies.append(time.monotonic() - started)
                record_property('foreground_seconds', latencies)
                assert max(latencies) < 1
            finally:
                blocker.rollback()
            assert completed.wait(3), 'The periodic worker did not publish after the writer was released'
            assert len(results) == 1
            result = results[0]
        if kind == 'snapshot':
            assert result is True
    assert not store.conn.in_transaction
    assert store.conn.execute('PRAGMA busy_timeout').fetchone()[0] == original_timeout
    if kind in ('snapshot', 'recommendation-write'):
        assert store.settings.get_setting('result') == 'published'
    if kind == 'provider-changed':
        assert store.conn.execute('SELECT fingerprint FROM enrichment_provider_config').fetchone()[0] == 'changed'


@pytest.mark.parametrize('kind', ['provider-changed', 'recommendation-write', 'snapshot'])
@pytest.mark.parametrize('ending', ['cancel', 'timeout'])
def test_contended_background_unit_cancels_or_times_out_without_partial_output(database, kind, ending, monkeypatch):
    store = database
    stopped = threading.Event()
    elapsed, waits = 0., []
    def advance(seconds):
        nonlocal elapsed
        waits.append(seconds)
        elapsed += seconds
    # Keep actual SQLITE_BUSY attempts and the production one-second deadline;
    # only the clock and sleeping beneath writer admission are controlled.
    if ending == 'timeout':
        monkeypatch.setattr(db_writes, 'time', SimpleNamespace(
            monotonic=lambda: elapsed, sleep=advance))
    if ending == 'cancel':
        store.conn.set_trace_callback(lambda sql: stopped.set() if sql == 'BEGIN IMMEDIATE' else None)
    with ExitStack() as stack:
        run = operation(store, kind, stack)
        with closing(sqlite3.connect(store._db_path)) as blocker:
            blocker.execute('BEGIN IMMEDIATE')
            started = time.monotonic()
            with pytest.raises(WorkClosing if ending == 'cancel' else sqlite3.OperationalError):
                with cancellable_work(stopped.is_set), background_reads():
                    run()
            assert time.monotonic() - started < (1 if ending == 'cancel' else 2)
        if ending == 'timeout':
            assert waits and elapsed == pytest.approx(1.)
        assert not store.conn.in_transaction
        assert store.settings.get_setting('result') is None
        assert store.conn.execute('SELECT fingerprint FROM enrichment_provider_config').fetchone()[0] == 'original'
        store.conn.set_trace_callback(None)
        stopped.clear()
        run()
    assert store.conn.execute('PRAGMA busy_timeout').fetchone()[0] == 5000
    if kind != 'provider-changed':
        assert store.settings.get_setting('result') == 'published'


def test_external_commit_while_publication_waits_still_rejects_stale_inputs(database):
    store = database
    attempted = threading.Event()
    with store.read_snapshot() as snapshot, closing(sqlite3.connect(store._db_path)) as blocker:
        assert snapshot.store.settings.get_setting('input') is None
        blocker.execute("INSERT INTO settings VALUES ('input','new')")
        store.conn.set_trace_callback(lambda sql: attempted.set() if sql == 'BEGIN IMMEDIATE' else None)
        with ThreadPoolExecutor(1) as workers:
            pending = workers.submit(snapshot.publish, lambda: pytest.fail('Published stale inputs'),
                                     validate_inputs=True)
            try:
                assert attempted.wait(2)
            finally:
                blocker.commit()
            assert pending.result(timeout=3) is False
    assert store.settings.get_setting('input') == 'new'
    with store.read_snapshot() as retry:
        assert retry.store.settings.get_setting('input') == 'new'
        assert publish_result(retry, 'fresh')
    assert store.settings.get_setting('result') == 'fresh'


def test_provider_configuration_and_refresh_frontier_rollback_together(database, monkeypatch):
    store = database
    start = provider_frontiers.start
    def failed(conn, *args):
        start(conn, *args)
        raise OSError('injected failure after configuration and frontier writes')
    with monkeypatch.context() as scope:
        scope.setattr(provider_frontiers, 'start', failed)
        with pytest.raises(OSError, match='injected failure'):
            store.enrichment_state.reconcile_provider_configuration(CHANGED)
    assert not store.conn.in_transaction
    assert store.conn.execute('SELECT fingerprint FROM enrichment_provider_config').fetchone()[0] == 'original'
    assert provider_frontiers.read(store.conn, 'deezer') is None
    store.enrichment_state.reconcile_provider_configuration(CHANGED)
    assert store.conn.execute('SELECT fingerprint FROM enrichment_provider_config').fetchone()[0] == 'changed'
