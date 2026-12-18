"""Hourly facts follow real reader/writer grants, including live and resumed work."""
import threading
import re
from contextvars import Context

import pytest
from fastapi.testclient import TestClient

from yt_playlist.controllers.worker_executions import WorkerExecutions
from yt_playlist.controllers.worker_timing import hourly_phases
from yt_playlist.core.activity import Activity, WorkClosing, WorkBudgetExceeded
from yt_playlist.core.worker_coordinator import EVIDENCE, URGENT, WorkerPublication, dispatch_finalizer, finalize
from yt_playlist.core.worker_ledger import WorkerLedger
from yt_playlist.core.worker_phases import waiting_for_publication


class Clock:
    def __init__(self):
        self.tick = 0.

    def now(self):
        return 10_000 + self.tick

    def advance(self, seconds):
        self.tick += seconds


def measured(tmp_path):
    clock = Clock()
    executions = WorkerExecutions(WorkerLedger(tmp_path / 'workers'), now=clock.now,
                                  monotonic=lambda: clock.tick)
    return clock, executions


def totals(executions):
    now, records = executions.timings()
    bars, jobs = hourly_phases(records, now=now)
    return {bar['key']: bar['seconds'] for bar in bars}, jobs


@pytest.mark.parametrize('worked', [True, False])
def test_overlapping_poll_keeps_busy_time_until_outcome_is_known(tmp_path, worked):
    clock, executions = measured(tmp_path)

    def poll():
        clock.advance(9)
        # A separate worker finishes while the catalog poll is still running.
        Context().run(executions.run, 'radio', clock.advance, 1)
        bars, jobs = totals(executions)
        assert bars == dict(idle=0, read=10, finalize=0)
        assert jobs['catalog_work_evidence']['read'] == 10
        clock.advance(6)
        Context().run(executions.run, 'home_followup', lambda: finalize(clock.advance, 2))
        clock.advance(2)
        return worked

    executions.run('catalog_work_evidence', poll, skip_empty=True)
    bars, jobs = totals(executions)
    assert jobs['radio']['read'] == 1
    assert jobs['home_followup']['finalize'] == 2
    if worked:
        assert bars == dict(idle=0, read=18, finalize=2)
        assert jobs['catalog_work_evidence']['read'] == 20
    else:
        assert bars == dict(idle=17, read=1, finalize=2)
        assert 'catalog_work_evidence' not in jobs
    restarted = WorkerExecutions(WorkerLedger(tmp_path / 'workers'), now=clock.now,
                                 monotonic=lambda: clock.tick)
    assert totals(restarted) == (bars, jobs)


def test_long_poll_clips_concurrent_work_to_the_hour_before_combining_spans(tmp_path):
    clock, executions = measured(tmp_path)

    def poll():
        Context().run(executions.run, 'radio', clock.advance, 60)
        clock.advance(3600)
        Context().run(executions.run, 'radio', clock.advance, 5)
        Context().run(executions.run, 'empty', lambda: 0, skip_empty=True)
        assert totals(executions)[1]['radio']['read'] == 5
        return True

    executions.run('catalog_work_evidence', poll, skip_empty=True)
    bars, jobs = totals(executions)
    assert bars == dict(idle=0, read=3600, finalize=0)
    assert jobs['catalog_work_evidence']['read'] == 3600
    assert jobs['radio']['read'] == 5
    assert 'empty' not in jobs


def test_live_nested_finalizers_and_persisted_restart_use_individual_calls(tmp_path):
    clock, executions = measured(tmp_path)
    clock.advance(5)
    with executions.track('enrichment'):
        clock.advance(10)
        def publish():
            clock.advance(2)
            bars, jobs = totals(executions)
            assert bars == dict(idle=5, read=10, finalize=2)
            assert jobs['enrichment']['max_finalize'] == 2
            finalize(clock.advance, 2)
        finalize(publish)
        clock.advance(6)
    bars, jobs = totals(executions)
    assert bars == dict(idle=5, read=16, finalize=4)
    assert jobs['enrichment'] == dict(read=16, finalize=4, read_percent=80,
                                      finalize_percent=20, max_finalize=4)
    restarted = WorkerExecutions(WorkerLedger(tmp_path / 'workers'), now=clock.now,
                                 monotonic=lambda: clock.tick)
    assert totals(restarted) == (bars, jobs)
    assert len(restarted.records()) == 1


def test_hour_cutoff_after_overlapping_writes_preserves_continuous_reading(
        tmp_path, file_backed_store, monkeypatch):
    from yt_playlist.composition import updatecheck
    from yt_playlist.web.app import create_app

    clock, executions = measured(tmp_path)

    def sweep():
        for _ in range(900):
            Context().run(executions.run, 'home', lambda: finalize(clock.advance, 1))
        clock.advance(1424.24)
        return True

    executions.run('catalog_work_evidence', sweep, skip_empty=True)
    assert totals(executions)[0] == dict(idle=0, read=1424.24, finalize=900)
    executions.run('radio_session', clock.advance, 2175.76)
    restarted = WorkerExecutions(WorkerLedger(tmp_path / 'workers'), now=clock.now,
                                 monotonic=lambda: clock.tick)
    for source in (executions, restarted):
        bars, jobs = totals(source)
        assert bars == dict(idle=0, read=3600, finalize=0)
        assert jobs['catalog_work_evidence']['read'] == 1424.24
        assert jobs['radio_session']['read'] == 2175.76
        assert 'home' not in jobs
    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
    app = create_app(file_backed_store, lambda: {}, now_fn=clock.now, background_work=False)
    app.state.ctx.work.executions = restarted
    with TestClient(app, base_url='http://127.0.0.1') as client:
        response = client.get('/worker-audit')
        assert response.status_code == 200
        assert 'data-phase="idle" data-seconds="0.0"' in response.text
        assert 'data-phase="read" data-seconds="3600.0"' in response.text
        assert 'data-phase="finalize" data-seconds="0.0"' in response.text


def test_hour_cutoff_inside_serial_write_and_after_longest_write(tmp_path):
    clock, executions = measured(tmp_path)

    def sweep():
        clock.advance(450)
        finalize(clock.advance, 900)
        clock.advance(974.24)
        return True

    executions.run('catalog_work_evidence', sweep, skip_empty=True)
    executions.run('radio_session', clock.advance, 2175.76)
    restarted = WorkerExecutions(WorkerLedger(tmp_path / 'workers'), now=clock.now,
                                 monotonic=lambda: clock.tick)
    for source in (executions, restarted):
        bars, jobs = totals(source)
        assert bars == dict(idle=0, read=3150, finalize=450)
        assert jobs['catalog_work_evidence']['read'] == 974.24
        assert jobs['catalog_work_evidence']['max_finalize'] == 900
    clock.advance(450)
    bars, jobs = totals(executions)
    assert bars == dict(idle=450, read=3150, finalize=0)
    assert jobs['catalog_work_evidence']['max_finalize'] is None


def test_hour_clipping_union_idle_and_unknown_older_history():
    second = 1_000_000_000
    observed = dict(kind='phases', id='measured', started_at=390, finished_at=4000,
                    jobs=['enrichment', 'home'], timeline=[
                        [10 * second, 'read', [1], []],
                        [15 * second, 'read', [0], []],
                        [5 * second, 'read', [0, 1], []],
                        [5 * second, 'read', [1], []],
                        [10 * second, 'finalize', [], [[0, 10 * second]]],
                        [2 * second, 'finalize', [], [[0, 2 * second]]],
                        [3562 * second, 'idle', [], []],
                        [second, 'finalize', [], [[1, 3605 * second]]],
                    ])
    # Same observation duplicated after an uncertain append is counted once.
    bars, jobs = hourly_phases([observed, observed], now=4000)
    assert {bar['key']: bar['seconds'] for bar in bars} == dict(idle=3562, read=25, finalize=13)
    assert sum(bar['seconds'] for bar in bars) == 3600
    assert sum(bar['percent'] for bar in bars) == pytest.approx(100)
    assert jobs['enrichment']['read'] == 20
    assert jobs['enrichment']['finalize'] == 12
    assert jobs['enrichment']['read_percent'] == 62.5
    assert jobs['enrichment']['finalize_percent'] == 37.5
    assert jobs['enrichment']['max_finalize'] == 10
    assert jobs['home']['max_finalize'] == 3605
    unknown, jobs = hourly_phases([], now=4000)
    assert all(bar['seconds'] == 0 for bar in unknown)
    assert jobs == {}


def test_empty_history_is_not_an_hour_of_idle_and_active_work_is_clipped(tmp_path):
    clock, executions = measured(tmp_path)
    assert totals(executions) == (dict(idle=0, read=0, finalize=0), {})
    with executions.track('home'):
        clock.advance(7200)
        assert totals(executions)[0] == dict(idle=0, read=3600, finalize=0)
        def publish():
            clock.advance(3605)
            bars, jobs = totals(executions)
            assert bars == dict(idle=0, read=0, finalize=3600)
            assert jobs['home']['max_finalize'] == 3605
        finalize(publish)
    assert totals(executions)[0] == dict(idle=0, read=0, finalize=3600)


def test_nested_jobs_do_not_charge_the_child_to_the_parent(tmp_path):
    clock, executions = measured(tmp_path)
    with executions.track('full'):
        clock.advance(3)
        with executions.track('bundles'):
            clock.advance(7)
        clock.advance(2)
    bars, jobs = totals(executions)
    assert bars == dict(idle=0, read=12, finalize=0)
    assert jobs['full']['read'] == 5
    assert jobs['bundles']['read'] == 7
    assert all(job['max_finalize'] is None for job in jobs.values())


@pytest.mark.parametrize('error,status', [(ValueError('provider'), 'failed'),
    (WorkClosing('closed'), 'cancelled'), (WorkBudgetExceeded('budget'), 'deferred')])
def test_failed_or_cancelled_work_retains_its_actual_finalize_time(tmp_path, error, status):
    clock, executions = measured(tmp_path)
    def work():
        clock.advance(3)
        def publish():
            clock.advance(2)
            raise error
        finalize(publish)
    with pytest.raises(type(error)) as caught:
        executions.run('home', work)
    assert caught.value is error
    assert executions.records()[0]['status'] == status
    assert totals(executions)[0] == dict(idle=0, read=3, finalize=2)
    assert totals(executions)[1]['home']['max_finalize'] == 2


def test_real_writer_queue_wait_is_excluded_and_publication_keeps_its_job(tmp_path, file_backed_store):
    clock, executions = measured(tmp_path)
    activity = Activity()
    activity.executions = executions
    activity.coordinator.writer = file_backed_store
    held, release = threading.Event(), threading.Event()
    prepared, publish_allowed = threading.Event(), threading.Event()
    def hold_writer():
        held.set()
        assert release.wait(5)
    def publish():
        assert file_backed_store.conn.execute('PRAGMA query_only').fetchone()[0] == 0
        file_backed_store.settings.set_setting('timing-probe', 'published')
        clock.advance(2)
    def calculate():
        assert file_backed_store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        clock.advance(10)
        prepared.set()
        assert publish_allowed.wait(5)
        finalize(publish)
        assert file_backed_store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        clock.advance(5)
    result = activity.start_worker(calculate, worker='library_taste')
    try:
        assert prepared.wait(5)
        hold = activity.coordinator.submit(hold_writer, priority=URGENT)
        assert held.wait(5)
        publish_allowed.set()
        with activity.coordinator._condition:
            assert activity.coordinator._condition.wait_for(
                lambda: any(isinstance(turn, WorkerPublication) for turn in activity.coordinator._turns.values()), timeout=5)
        clock.advance(30)
        assert totals(executions)[0] == dict(idle=30, read=10, finalize=0)
        release.set()
        hold.result(5)
        result.result(5)
        bars, jobs = totals(executions)
        assert bars == dict(idle=30, read=15, finalize=2)
        assert set(jobs) == {'library_taste'}
        assert jobs['library_taste']['finalize_percent'] == pytest.approx(2 / 17 * 100)
        assert jobs['library_taste']['max_finalize'] == 2
        assert file_backed_store.settings.get_setting('timing-probe') == 'published'
    finally:
        publish_allowed.set()
        release.set()
        activity.coordinator.shutdown()
        assert activity.coordinator.join(5)


def test_dispatched_save_keeps_its_time_when_calculation_finishes_first(tmp_path):
    clock, executions = measured(tmp_path)
    activity = Activity()
    activity.executions = executions
    entered, release = threading.Event(), threading.Event()
    publications = []

    def publish():
        entered.set()
        assert release.wait(5)

    def calculate():
        clock.advance(2)
        publications.append(dispatch_finalizer(publish))
        clock.advance(3)
        assert not entered.is_set()

    calculation = activity.start_worker(calculate, worker='stories')
    try:
        calculation.result(5)
        assert entered.wait(5)
        clock.advance(4)
        assert totals(executions)[0] == dict(idle=0, read=5, finalize=4)
        release.set()
        publications[0].result(5)
        clock.advance(2)
        bars, jobs = totals(executions)
        assert bars == dict(idle=2, read=5, finalize=4)
        assert jobs['stories']['read'] == 5
        assert jobs['stories']['finalize'] == 4
        assert jobs['stories']['max_finalize'] == 4
    finally:
        release.set()
        activity.coordinator.shutdown()
        assert activity.coordinator.join(5)


def test_concurrent_evidence_and_calculation_are_not_added_to_global_wall_time(tmp_path):
    clock, executions = measured(tmp_path)
    activity = Activity()
    activity.executions = executions
    started, release = threading.Event(), threading.Event()
    def calculate():
        started.set()
        assert release.wait(5)
    calculation = activity.start_worker(calculate, worker='enrichment')
    try:
        assert started.wait(5)
        clock.advance(5)
        evidence = activity.coordinator.submit(
            lambda: activity.run_worker('playback_feedback', clock.advance, 10), priority=EVIDENCE)
        evidence.result(5)
        clock.advance(5)
        release.set()
        calculation.result(5)
        bars, jobs = totals(executions)
        assert bars == dict(idle=0, read=20, finalize=0)
        assert jobs['enrichment']['read'] == 20
        assert jobs['playback_feedback']['read'] == 10
        # A later completed job persisted a snapshot of the still-active reader.
        retained = executions.ledger.records(timings=True)
        earlier = next(row for row in retained if row['finished_at'] == 10_015)
        assert set(earlier['jobs']) == {'enrichment', 'playback_feedback'}
    finally:
        release.set()
        activity.coordinator.shutdown()
        assert activity.coordinator.join(5)


def test_malformed_phase_record_does_not_hide_later_runs_or_intervals(tmp_path):
    clock, executions = measured(tmp_path)
    executions.ledger.append(dict(kind='phases', id='broken', started_at=10000,
        finished_at=10001, phases=[dict(job='home', phase='finalize', started_at=10000,
            finished_at=10001, call_duration=-1)]))
    clock.advance(1)
    executions.run('home', clock.advance, 4)
    assert len(executions.records()) == 1
    bars, jobs = totals(executions)
    assert bars == dict(idle=1, read=4, finalize=0)
    assert jobs['home']['max_finalize'] is None


def test_scheduled_and_requested_worker_facts_reach_the_normal_audit_route(
        tmp_path, file_backed_store, monkeypatch):
    from yt_playlist.composition import updatecheck
    from yt_playlist.web.app import create_app
    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
    clock, executions = measured(tmp_path)
    app = create_app(file_backed_store, lambda: {}, now_fn=clock.now, background_work=False)
    assert app.state.ctx.work.executions.phase_clock is app.state.ctx.work.coordinator.phase_clock
    app.state.ctx.work.executions = executions
    def work():
        clock.advance(3)
        finalize(clock.advance, 1)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        activity = app.state.ctx.work
        activity.schedule('hourly maintenance', lambda: activity.run_worker('library_taste', work)).result(5)
        activity.start_worker(work, worker='playlist_enrichment').result(5)
        response = client.get('/worker-audit')
        assert response.status_code == 200
        for key in ('library_taste', 'playlist_enrichment'):
            row = re.search(r'<tr\b[^>]*data-worker-job="' + key + r'".*?</tr>', response.text, re.S).group()
            assert 'data-finalize="25.0"' in row
            assert 'data-maxfinalize="1.0"' in row
            assert '<span>75.0%</span><span>25.0%</span>' in row
        assert 'data-phase="read" data-seconds="6.0"' in response.text
        assert 'data-phase="finalize" data-seconds="2.0"' in response.text


def test_rapid_finalizers_coalesce_phase_flushes_while_keeping_live_timings_exact(tmp_path):
    clock, executions = measured(tmp_path)
    with executions.track('library_sync'):
        for _ in range(20):
            clock.advance(0.1)
            with waiting_for_publication():
                pass
            finalize(clock.advance, 0.05)
        # 20 iterations * 0.15s = 3.0s (< 5.0s flush interval): zero phase records written yet,
        # while live timings already reflect the exact 2.0s read + 1.0s finalize.
        assert executions.ledger.records(timings=True) == []
        bars, jobs = totals(executions)
        assert bars['read'] == pytest.approx(2.0)
        assert bars['finalize'] == pytest.approx(1.0)
        assert jobs['library_sync']['max_finalize'] == pytest.approx(0.05)
        # Advance past the 5s coalesce interval and finalize once more -> flushes one single record.
        clock.advance(2.5)
        with waiting_for_publication():
            pass
    flushed = executions.ledger.records(timings=True)
    assert len(flushed) == 1
    restarted = WorkerExecutions(WorkerLedger(tmp_path / 'workers'), now=clock.now,
                                 monotonic=lambda: clock.tick)
    assert totals(restarted) == totals(executions)


def test_clean_shutdown_flushes_recent_worker_phase_timings(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from yt_playlist.web.app_lifecycle import drain_application

    clock, executions = measured(tmp_path)
    activity = Activity()
    activity.executions = executions
    with executions.track('enrichment'):
        clock.advance(3.0)
    # Within the 5-second coalesce window, nothing has flushed to disk yet.
    assert executions.ledger.records(timings=True) == []

    async def noop_close():
        return None

    ctx = SimpleNamespace(
        work=activity,
        radio=SimpleNamespace(stop_workers=lambda: None),
        pending_restart=SimpleNamespace(close=noop_close),
        rec_worker=SimpleNamespace(shutdown=lambda: None, finish_shutdown=lambda: None),
        enrich_worker=SimpleNamespace(shutdown=lambda: None),
        updater=None,
    )
    asyncio.run(drain_application(
        ctx, threading.Event(), threading.Lock(), SimpleNamespace(stop=lambda: None), (), timeout=5.0))
    flushed = executions.ledger.records(timings=True)
    assert len(flushed) == 1
    restarted = WorkerExecutions(WorkerLedger(tmp_path / 'workers'), now=clock.now,
                                 monotonic=lambda: clock.tick)
    assert totals(restarted)[1]['enrichment']['read'] == pytest.approx(3.0)


def test_high_frequency_phase_switches_serialize_to_one_compact_timeline(tmp_path):
    clock, executions = measured(tmp_path)
    with executions.track('retention'):
        for i in range(1000):
            clock.advance(0.002)
            with waiting_for_publication():
                pass
            finalize(clock.advance, 0.003 if i != 500 else 0.015)
    phase_files = list((tmp_path / 'workers').glob('phases-*.jsonl'))
    assert len(phase_files) == 1
    lines = phase_files[0].read_text().splitlines()
    assert len(lines) == 1
    assert len(lines[0]) < 512
    # The first batch flushed between calls. Shutdown persists the remaining
    # few milliseconds before a new session reads the timeline.
    live = totals(executions)
    executions.observe(force=True)
    restarted = WorkerExecutions(WorkerLedger(tmp_path / 'workers'), now=clock.now,
                                 monotonic=lambda: clock.tick)
    assert totals(restarted) == live
    bars, jobs = totals(restarted)
    assert bars['read'] == pytest.approx(2.0)
    assert bars['finalize'] == pytest.approx(3.012)
    assert jobs['retention']['max_finalize'] == pytest.approx(0.015)


def test_hourly_phases_combines_multiple_clock_observations():
    second = 1_000_000_000
    earlier = dict(
        kind='phases', id='before', started_at=3000, finished_at=3500,
        jobs=['enrichment'], timeline=[[100 * second, 'read', [0], []],
                                       [10 * second, 'finalize', [], [[0, 10 * second]]],
                                       [390 * second, 'idle', [], []]],
    )
    later = dict(
        kind='phases', id='after', started_at=3500, finished_at=4000,
        jobs=['enrichment'], timeline=[[200 * second, 'read', [0], []],
                                       [15 * second, 'finalize', [], [[0, 15 * second]]],
                                       [5 * second, 'finalize', [], [[0, 5 * second]]],
                                       [280 * second, 'idle', [], []]],
    )
    bars, jobs = hourly_phases([earlier, later], now=4000)
    by_key = {bar['key']: bar['seconds'] for bar in bars}
    assert by_key == dict(idle=670.0, read=300.0, finalize=30.0)
    assert jobs['enrichment']['read'] == pytest.approx(300.0)
    assert jobs['enrichment']['finalize'] == pytest.approx(30.0)
    assert jobs['enrichment']['max_finalize'] == pytest.approx(15.0)
