"""Slow SQLite calls and connection-lock waits retain separate, sanitized timings."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime
import json
import logging
from yt_playlist.core import sqlite as sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from tests.store_fixture_support import bounded_consumer_schema
from yt_playlist.core import db_diagnostics as diagnostics
from yt_playlist.core import lock_diagnostics
from yt_playlist.core.connection_lock import ConnectionLock
from yt_playlist.core.read_role import background_reads
from yt_playlist.core.activity import WorkClosing, cancellable_work
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.repos.base import Repo, synchronized


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema):
    return _pristine_empty_schema


@pytest.fixture
def clock(monkeypatch, caplog):
    value = [0.]
    monkeypatch.setattr(diagnostics, "monotonic", lambda: value[0])
    monkeypatch.setattr(lock_diagnostics, "monotonic", lambda: value[0])
    caplog.set_level(logging.WARNING, logger="yt_playlist.database")
    return value


class ProbeRepo(Repo):
    @synchronized
    def query(self, sql, values=()):
        return self.conn.execute(sql, values).fetchall()


@pytest.fixture
def lock_probe():
    # The live window owns these real diagnostic/lock collaborators,
    # without needing application repositories or an installed schema.
    with closing(sqlite3.connect(':memory:', check_same_thread=False,
                               factory=diagnostics.DiagnosticConnection)) as conn:
        yield SimpleNamespace(conn=conn, _lock=ConnectionLock())


def test_slow_sql_identifies_operation_phase_and_site_without_values(store, clock, caplog):
    def slow(value):
        clock[0] += diagnostics.SLOW_SQL_SECONDS
        return value

    store.conn.create_function("slow", 1, slow)
    with work_span("trend rollups"):
        result = ProbeRepo(store).query("SELECT slow(?), 'literal-private-title'", ("private-credential",))
    assert result[0][0] == "private-credential"
    message = caplog.text
    assert "Slow SQL" in message and "operation=ProbeRepo.query" in message
    assert "phase=trend rollups" in message and "elapsed=0.250s" in message
    assert "statement=SELECT" in message and "sql_id=" in message
    assert "site=test_db_diagnostics.py:" in message
    assert "private-credential" not in message and "literal-private-title" not in message
    assert "lock wait" not in message


@pytest.mark.parametrize("fetch", ["fetchall", "fetchone", "fetchmany", "iterate"])
def test_fetch_time_accumulates_without_counting_python_time(store, clock, caplog, fetch):
    def scan(value):
        clock[0] += .125
        return value

    store.conn.create_function("scan", 1, scan)
    cursor = store.conn.cursor().execute(
        "WITH values_to_scan(n) AS (VALUES(1),(2),(3),(4)) SELECT scan(n) FROM values_to_scan")
    # Time spent by the caller between fetches is outside the SQL measurement.
    clock[0] += 20
    if fetch == "fetchall":
        rows = cursor.fetchall()
    elif fetch == "fetchmany":
        cursor.arraysize = 2
        rows = cursor.fetchmany(2) + cursor.fetchmany()
    elif fetch == "fetchone":
        rows = [cursor.fetchone() for _ in range(4)]
    else:
        rows = list(cursor)
    assert [row[0] for row in rows] == [1, 2, 3, 4]
    records = [r.message for r in caplog.records if "Slow SQL" in r.message]
    assert len(records) == 1
    expected = {"fetchall": "0.500", "fetchmany": "0.375", "iterate": "0.375"}.get(fetch, "0.250")
    assert f"elapsed={expected}s" in records[0]


@pytest.mark.parametrize("cancelled", [False, True])
def test_failed_and_cancelled_sql_are_timed_without_exception_contents(store, clock, caplog, cancelled):
    stop = threading.Event()

    def fail():
        clock[0] += 1
        if cancelled:
            stop.set()
            return 1
        raise ValueError("private-provider-error")

    store.conn.create_function("fail", 0, fail)
    with pytest.raises(WorkClosing if cancelled else sqlite3.OperationalError):
        with work_span("first-play refresh"), cancellable_work(stop.is_set):
            ProbeRepo(store).query("""WITH RECURSIVE n(i) AS (
                VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i < 2000)
                SELECT fail() FROM n""")
    assert "outcome=" + ("cancelled" if cancelled else "failed") in caplog.text
    assert "phase=first-play refresh" in caplog.text
    assert "private-provider-error" not in caplog.text
    # A failed statement must not poison later calls or retain its operation context.
    caplog.clear()
    assert store.conn.execute("SELECT 1").fetchone()[0] == 1
    assert not caplog.records


def test_contended_connection_lock_is_not_reported_as_sql_execution(store, clock, caplog, monkeypatch):
    waiting = threading.Event()
    underlying = store._lock._lock

    def acquire(*args):
        waiting.set()
        return underlying.acquire(*args)

    with store._lock, ThreadPoolExecutor(1) as pool:
        monkeypatch.setattr(store._lock, '_lock', SimpleNamespace(acquire=acquire, release=underlying.release))
        future = pool.submit(ProbeRepo(store).query, "SELECT 1")
        try:
            assert waiting.wait(2)
            clock[0] += 1
        finally:
            # The context still owns one acquisition; release only the waiter's blocker here.
            store._lock.release()
        try:
            assert future.result(2)[0][0] == 1
        finally:
            store._lock.acquire()
    assert "Slow database lock wait" in caplog.text
    assert "operation=ProbeRepo.query" in caplog.text and "elapsed=1.000s" in caplog.text
    assert "Slow SQL" not in caplog.text


def test_fast_operations_and_nested_phases_are_quiet(store, clock, caplog):
    with work_span("outer"):
        with work_span("inner"):
            assert diagnostics.current_phase() == "inner"
        assert diagnostics.current_phase() == "outer"
        assert ProbeRepo(store).query("SELECT 1")[0][0] == 1
    assert diagnostics.current_phase() == "unscoped"
    assert not caplog.records


@pytest.mark.parametrize('memory', [False, True])
def test_sqlite_full_keeps_error_and_reports_capacity_separately_from_page_limits(tmp_path, caplog, monkeypatch, memory):
    target = ':memory:' if memory else str(tmp_path / 'limited.db')
    with closing(sqlite3.connect(target, factory=diagnostics.DiagnosticConnection)) as conn:
        conn.execute('CREATE TABLE probe(value BLOB)')
        pages = conn.execute('PRAGMA page_count').fetchone()[0]
        conn.execute(f'PRAGMA max_page_count={pages}')
        with pytest.raises(sqlite3.OperationalError) as caught, work_span('limited publication'):
            conn.execute('INSERT INTO probe VALUES (?)', (b'private-value' * 8192,))
        assert caught.value.sqlite_errorcode == sqlite3.SQLITE_FULL
        records = [row.getMessage() for row in caplog.records if 'SQLite storage failure:' in row.getMessage()]
        assert len(records) == 1
        detail = json.loads(records[0].split('SQLite storage failure: ', 1)[1])
        assert detail['code'] == sqlite3.SQLITE_FULL and detail['name'] == 'SQLITE_FULL'
        assert detail['phase'] == 'limited publication' and detail['stage'] == 'execute'
        assert detail['limits']['page_count'] == detail['limits']['max_page_count'] == pages
        assert detail['databases'][0][2] == ('' if memory else target)
        assert detail['filesystems']['SQLITE_TMPDIR']['available_bytes'] > 0
        assert detail['pid'] > 0 and 'private-value' not in records[0]
        assert conn.execute('SELECT COUNT(*) FROM probe').fetchone()[0] == 0
        conn.execute('PRAGMA max_page_count=1024')
        conn.execute('INSERT INTO probe VALUES (1)')
        assert conn.execute('SELECT value FROM probe').fetchone()[0] == 1
        if memory:
            def unavailable():
                raise OSError('private-capacity-probe-error')

            monkeypatch.setattr(diagnostics.tempfile, 'gettempdir', unavailable)
            conn.execute(f'PRAGMA max_page_count={pages}')
            with pytest.raises(sqlite3.OperationalError) as again:
                conn.execute('INSERT INTO probe VALUES (zeroblob(1048576))')
            assert again.value.sqlite_errorcode == sqlite3.SQLITE_FULL
            assert 'diagnostic_error' in caplog.text
            assert 'private-capacity-probe-error' not in caplog.text


def test_storage_failure_details_reports_sqlite_o_tmpfile_descriptors(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    if not hasattr(os, 'O_TMPFILE') or not Path('/proc/self/fd').is_dir():
        pytest.skip('Linux O_TMPFILE and /proc/self/fd required')
    temp_dir = tmp_path / 'sqlite-tmp'
    temp_dir.mkdir()
    monkeypatch.setenv('SQLITE_TMPDIR', str(temp_dir))
    try:
        fd = os.open(str(temp_dir), os.O_RDWR | os.O_TMPFILE, 0o600)
    except OSError:
        pytest.skip('Filesystem does not support O_TMPFILE')
    try:
        os.write(fd, b'x' * 4096)
        with closing(sqlite3.connect(':memory:')) as conn:
            err = sqlite3.OperationalError('database or disk is full')
            err.sqlite_errorcode = sqlite3.SQLITE_FULL
            detail = diagnostics._storage_detail(conn, err, 'execute')
        reported = [row for row in detail['sqlite_temporary_files']
                    if Path(row['path'].removesuffix(' (deleted)')).is_relative_to(temp_dir)]
        assert len(reported) == 1
        assert reported[0]['bytes'] == 4096
    finally:
        os.close(fd)


def test_reusing_a_cursor_does_not_combine_separate_fast_queries(store, clock, caplog):
    def short():
        clock[0] += diagnostics.SLOW_SQL_SECONDS - .01
        return 1

    store.conn.create_function("short", 0, short)
    cursor = store.conn.cursor()
    for _ in range(3):
        assert cursor.execute("SELECT short()").fetchone()[0] == 1
    assert not caplog.records


@pytest.mark.parametrize("elapsed,warn", [(.099, False), (.1, True)])
def test_lock_warning_threshold(store, clock, caplog, monkeypatch, elapsed, warn):
    def acquire(*args):
        clock[0] += elapsed
        return False

    monkeypatch.setattr(store._lock, '_lock', SimpleNamespace(acquire=acquire))
    assert not store._lock.acquire(False)
    assert ("Slow database lock wait" in caplog.text) is warn


def test_cancelled_lock_wait_retains_phase_and_releases_ownership(store, clock, caplog, monkeypatch):
    def stop():
        clock[0] += 1
        raise WorkClosing("private-cancellation-detail")

    with monkeypatch.context() as patch:
        patch.setattr(store._lock, '_lock', SimpleNamespace(acquire=lambda *args: stop()))
        with pytest.raises(WorkClosing), work_span("trend rollups"):
            ProbeRepo(store).query("SELECT 1")
    assert "Slow database lock wait" in caplog.text
    assert "operation=ProbeRepo.query" in caplog.text and "phase=trend rollups" in caplog.text
    assert "outcome=cancelled" in caplog.text and "elapsed=1.000s" in caplog.text
    assert "Slow SQL" not in caplog.text and "private-cancellation-detail" not in caplog.text
    assert not store._lock.held_by_current_thread
    assert ProbeRepo(store).query("SELECT 1")[0][0] == 1


def test_unsuccessful_timed_lock_acquisition_is_identified(store, clock, caplog, monkeypatch):
    def busy(*args):
        clock[0] += 1
        return False

    monkeypatch.setattr(store._lock, '_lock', SimpleNamespace(acquire=busy))
    assert not store._lock.acquire(timeout=1)
    assert "Slow database lock wait" in caplog.text and "outcome=busy" in caplog.text
    assert "Slow SQL" not in caplog.text


def test_background_waits_are_bounded_with_accurate_summaries_and_worse_waits(clock, caplog):
    caplog.set_level(logging.DEBUG, logger="yt_playlist.database")
    recorder = diagnostics.LockWaitDiagnostics(interval=10)
    with diagnostics.database_operation('ProviderRepo.publish'), work_span('enrichment'):
        for _ in range(20):
            recorder.record(.125, 'ok', background=True)
        # New, materially worse contention is visible without waiting for a summary.
        recorder.record(.5, 'ok', background=True)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2
        assert 'elapsed=0.125s' in warnings[0].message
        assert 'elapsed=0.500s' in warnings[1].message
        clock[0] = 10
        recorder.flush()
        summaries = [r.message for r in caplog.records if r.message.startswith('Database lock summary:')]
        assert len(summaries) == 1
        assert 'interval=10.0s operation=ProviderRepo.publish phase=enrichment' in summaries[0]
        assert 'count=21 wait_total=3.000s wait_max=0.500s' in summaries[0]
        assert not recorder.groups
        recorder.record(.125, 'ok', background=True)
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 3


def test_background_summary_state_is_bounded_for_many_operations(clock, caplog):
    caplog.set_level(logging.INFO, logger="yt_playlist.database")
    recorder = diagnostics.LockWaitDiagnostics(max_groups=3)
    for i in range(100):
        with diagnostics.database_operation(f'operation{i}'), work_span(f'phase{i}'):
            recorder.record(.125, 'ok', background=True)
    assert len(recorder.groups) == 4  # Three named groups and one shared overflow group.
    assert sum(s['count'] for s in recorder.groups.values()) == 100
    recorder.flush(force=True)
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 4
    assert len([r for r in caplog.records if 'Database lock summary:' in r.message]) == 4
    assert any('operation=other phase=other outcome=ok count=97' in r.message for r in caplog.records)


def test_foreground_waits_and_background_failures_are_never_aggregated(clock, caplog):
    recorder = diagnostics.LockWaitDiagnostics()
    for _ in range(3):
        recorder.record(.125, 'ok', background=False)
        recorder.record(.001, 'failed', background=True)
        recorder.record(0, 'cancelled', background=True)
    assert len(caplog.records) == 9
    assert all(r.levelno == logging.WARNING for r in caplog.records)
    assert not recorder.groups


def test_live_log_window_reports_real_connection_contention(lock_probe, tmp_path, caplog):
    """Exercise RLock contention and inspect a fresh, timestamped log."""
    store = lock_probe
    caplog.set_level(logging.DEBUG, logger='yt_playlist.database')
    path = tmp_path / 'connection-lock.log'
    handler = logging.FileHandler(path)
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    diagnostics.logger.addHandler(handler)
    started = datetime.now().astimezone().isoformat(timespec='milliseconds')
    try:
        for background in (True, False):
            owned, release_owner = threading.Event(), threading.Event()
            def owner():
                with store._lock:
                    owned.set()
                    assert release_owner.wait(3)
            def acquire():
                assert owned.wait(3)
                phase = 'live probe: background contention' if background else 'live probe: foreground contention'
                with background_reads() if background else nullcontext(), work_span(phase):
                    return ProbeRepo(store).query('SELECT 1')
            # An owner and a waiter share this connection lock. A separate timer frees it
            # after a measurable interval, including for the blocking foreground acquisition.
            with ThreadPoolExecutor(2) as pool:
                owner_future = pool.submit(owner)
                assert owned.wait(3)
                timer = threading.Timer(.2, release_owner.set)
                timer.start()
                try:
                    assert pool.submit(acquire).result(3)[0][0] == 1
                finally:
                    release_owner.set()
                    timer.cancel()
                    timer.join()
                owner_future.result(3)
        store._lock._diagnostics.flush(force=True)
    finally:
        diagnostics.logger.removeHandler(handler)
        handler.close()
    ended = datetime.now().astimezone().isoformat(timespec='milliseconds')
    log = path.read_text()
    warnings = [line for line in log.splitlines() if 'Slow database lock wait' in line]
    assert len(warnings) == 2
    assert 'phase=live probe: background contention' in warnings[0] and 'background=True' in warnings[0]
    assert 'phase=live probe: foreground contention' in warnings[1] and 'background=False' in warnings[1]
    assert all('outcome=ok' in line for line in warnings)
    print(f'Live lock log window: start={started} end={ended} path={path}')


@pytest.mark.parametrize("batch", ["executemany", "executescript"])
def test_batch_statements_are_timed_and_private(store, clock, caplog, batch):
    store.conn.execute("CREATE TEMP TABLE diagnostic_batch(value)")

    def slow(value):
        clock[0] += .25
        return value

    store.conn.create_function("slow", 1, slow)
    if batch == "executemany":
        store.conn.executemany("INSERT INTO diagnostic_batch VALUES (slow(?))", [("private-title",)])
    else:
        store.conn.executescript("INSERT INTO diagnostic_batch VALUES (slow('private-title'));")
    assert f"stage={batch}" in caplog.text and "elapsed=0.250s" in caplog.text
    assert "private-title" not in caplog.text


@pytest.mark.parametrize("finish", ["commit", "rollback", "context", "failed_commit"])
def test_transaction_completion_is_timed(store, clock, caplog, monkeypatch, finish):
    store.conn.execute("CREATE TEMP TABLE diagnostic_parent(id PRIMARY KEY)")
    store.conn.execute("""CREATE TEMP TABLE diagnostic_child(parent REFERENCES diagnostic_parent(id)
                       DEFERRABLE INITIALLY DEFERRED)""")
    store.conn.execute("INSERT INTO diagnostic_child VALUES (1)")
    times = iter((0., 1.))
    monkeypatch.setattr(diagnostics, "monotonic", lambda: next(times))
    if finish == "context":
        with pytest.raises(sqlite3.IntegrityError):
            with store.conn:
                pass
    elif finish == "failed_commit":
        with pytest.raises(sqlite3.IntegrityError):
            store.conn.commit()
    elif finish == "rollback":
        store.conn.rollback()
    else:
        # Satisfy the deferred constraint before measuring the successful commit.
        monkeypatch.setattr(diagnostics, "monotonic", lambda: clock[0])
        store.conn.execute("INSERT INTO diagnostic_parent VALUES (1)")
        monkeypatch.setattr(diagnostics, "monotonic", lambda: next(times))
        store.conn.commit()
    monkeypatch.setattr(diagnostics, "monotonic", lambda: clock[0])
    store.conn.rollback()
    assert "stage=transaction" in caplog.text and "elapsed=1.000s" in caplog.text
    outcome = "failed" if finish in {"context", "failed_commit"} else "ok"
    assert f"outcome={outcome}" in caplog.text


def test_maintenance_reader_uses_the_same_sql_diagnostics(store, clock, caplog):
    with store.read_snapshot() as snapshot:
        def slow():
            clock[0] += 1
            return 1
        snapshot.store.conn.create_function("slow", 0, slow)
        assert ProbeRepo(snapshot.store).query("SELECT slow()")[0][0] == 1
    assert "Slow SQL" in caplog.text and "operation=ProbeRepo.query" in caplog.text


@pytest.mark.parametrize('commit_s,level', [(.01, logging.DEBUG), (.4, logging.INFO)])
def test_publication_timings_separate_lock_wait_commit_and_checkpoint(clock, caplog, monkeypatch, commit_s, level):
    cpu = [0.]
    monkeypatch.setattr(diagnostics, 'thread_time', lambda: cpu[0])
    caplog.set_level(logging.DEBUG, logger='yt_playlist.database')

    @contextmanager
    def delayed_lock():
        clock[0] += .2
        yield

    timings = diagnostics.PublicationTimings()
    with work_span('rec: cluster surfaces and PPR'):
        with timings.locked(delayed_lock()):
            with timings.measure('commit'):
                clock[0] += commit_s
                cpu[0] += .001
        with timings.measure('checkpoint'):
            clock[0] += .5
            cpu[0] += .01
        timings.report('published')
    assert len(caplog.records) == 1
    record = caplog.records[0]
    phase, outcome, stages = record.args
    assert phase == 'rec: cluster surfaces and PPR' and outcome == 'published'
    assert record.levelno == level
    assert stages['lock_wait'] == {'wall_s': .2, 'cpu_s': 0.}
    assert stages['lock'] == stages['commit'] == {'wall_s': commit_s, 'cpu_s': .001}
    assert stages['checkpoint'] == {'wall_s': .5, 'cpu_s': .01}
