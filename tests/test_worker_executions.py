"""All worker outcomes reach one durable ledger without changing execution."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from yt_playlist.controllers.worker_executions import WorkerExecutions
from yt_playlist.core.activity import Activity, WorkClosing, WorkBudgetExceeded
from yt_playlist.core.worker_ledger import WorkerLedger
from yt_playlist.rec.worker_queue import Job, PendingJobs


@pytest.fixture
def executions(tmp_path):
    return WorkerExecutions(WorkerLedger(tmp_path / 'workers'))


def test_success_uses_elapsed_time_even_when_wall_clock_moves_back(tmp_path):
    clock = SimpleNamespace(wall=100, elapsed=4.)
    controller = WorkerExecutions(WorkerLedger(tmp_path), now=lambda: clock.wall, monotonic=lambda: clock.elapsed)
    def finish():
        clock.wall, clock.elapsed = 90, 4.125
        return 17
    assert controller.run('enrichment', finish) == 17
    assert controller.records() == [dict(job='enrichment', started_at=100, finished_at=90,
                                        duration=.125, status='completed', result='17 processed')]


@pytest.mark.parametrize('error,status', [
    (ValueError('failed'), 'failed'), (WorkClosing('closing'), 'cancelled'),
    (WorkBudgetExceeded('budget'), 'deferred'), (asyncio.CancelledError(), 'cancelled'),
])
def test_finally_records_exceptions_and_reraises_original(executions, error, status):
    def fail():
        raise error
    with pytest.raises(type(error)) as caught:
        executions.run('groups', fail)
    assert caught.value is error
    assert executions.records()[0]['status'] == status


def test_handled_job_failure_is_not_reported_as_success(executions):
    job = SimpleNamespace(outcome=None, error=None)
    def work():
        job.error = 'an internal diagnostic that must stay out of the audit'
    executions.run('manual_sync', work, outcome=lambda: job)
    row, = executions.records()
    assert row['status'] == 'failed'
    assert 'internal diagnostic' not in json.dumps(row)


def test_empty_poll_is_skipped_but_failure_is_still_recorded(executions):
    executions.run('playback_feedback', lambda: 0, skip_empty=True)
    assert executions.records() == []
    with pytest.raises(ValueError):
        executions.run('playback_feedback', lambda: int('bad'), skip_empty=True)
    assert executions.records()[0]['status'] == 'failed'


def test_ledger_failure_never_changes_worker_result_or_exception(executions, monkeypatch):
    def fail(record):
        raise OSError('full')
    monkeypatch.setattr(executions.ledger, 'append', fail)
    assert executions.run('home', lambda: 4) == 4
    with pytest.raises(ValueError, match='original'):
        executions.run('home', lambda: (_ for _ in ()).throw(ValueError('original')))


def test_rotation_shared_writers_and_restart(tmp_path):
    ledger = WorkerLedger(tmp_path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda n: ledger.append(dict(job=f'job-{n % 3}', started_at=86_399,
            finished_at=86_399 + n % 2, duration=.1, status='completed', result='')), range(120)))
    assert {path.name for path in tmp_path.iterdir()} == {'1970-01-01.jsonl', '1970-01-02.jsonl'}
    restored = WorkerExecutions(WorkerLedger(tmp_path))
    assert len(restored.records()) == 120
    assert {row['job'] for row in restored.records()} == {'job-0', 'job-1', 'job-2'}


def test_interrupted_tail_does_not_hide_later_runs(tmp_path):
    path = tmp_path / '1970-01-01.jsonl'
    path.write_bytes(b'{"job":"interrupted"')
    ledger = WorkerLedger(tmp_path)
    ledger.append(dict(job='home', started_at=1, finished_at=2, duration=1, status='completed'))
    assert [row['job'] for row in ledger.records()] == ['home']


def test_coordinated_activity_records_execution_and_releases_admission(executions):
    work = Activity()
    work.executions = executions
    job = SimpleNamespace(error=None, outcome='completed')
    try:
        work.start_worker(lambda: setattr(job, 'error', 'handled'),
                          worker='fresh_pool', outcome=lambda: job).result(timeout=2)
        assert work.active == ()
        assert executions.records()[0]['status'] == 'failed'
        work.close_admission()
        with pytest.raises(WorkClosing):
            work.start_worker(lambda: None, worker='library_pool')
    finally:
        work.close_admission()
        work.coordinator.shutdown()
        assert work.coordinator.join(2)
    assert len(executions.records()) == 1


def test_same_job_nested_boundary_counts_once(executions):
    executions.run('home', executions.run, 'home', lambda: 1)
    assert len(executions.records()) == 1


def test_nested_boundary_reports_a_failure_handled_by_the_worker(executions):
    def work():
        with executions.track('bundles') as execution:
            execution.status = 'failed'
    executions.run('bundles', work)
    row, = executions.records()
    assert row['status'] == 'failed'


def test_outcome_description_failure_does_not_replace_original_exception(executions):
    def broken_outcome():
        raise TypeError('diagnostic')
    def fail():
        raise ValueError('original')
    with pytest.raises(ValueError, match='original'):
        executions.run('home', fail, outcome=broken_outcome)
    assert executions.records()[0]['status'] == 'failed'


def test_all_inventory_jobs_have_execution_wiring():
    """A new audit row cannot claim monitoring without a worker boundary."""
    import ast
    from pathlib import Path
    import yt_playlist
    from yt_playlist.controllers.worker_audit import OTHER_JOBS, ON_DEMAND_JOBS

    wired = set()
    for path in Path(yt_playlist.__file__).parent.rglob('*.py'):
        tree = ast.parse(path.read_text())
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call):
                continue
            method = (call.func.attr if isinstance(call.func, ast.Attribute) else
                      call.func.id if isinstance(call.func, ast.Name) else None)
            candidates = []
            if method in {'run_worker', 'worker', 'worker_run', 'execute'} and call.args:
                candidates.append(call.args[0])
            if method == 'start_worker':
                candidates.extend(item.value for item in call.keywords if item.arg == 'worker')
            for key in candidates:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    wired.add(key.value)
                elif isinstance(key, ast.IfExp):
                    wired.update(node.value for node in (key.body, key.orelse) if isinstance(node, ast.Constant))
    # Sync chooses the same run boundary using its explicit automatic flag.
    from yt_playlist.controllers.sync_commands import SyncCommands
    import inspect
    sync = ast.parse(inspect.getsource(inspect.getmodule(SyncCommands)))
    wired.update(node.value for node in ast.walk(sync) if isinstance(node, ast.Constant)
                 and node.value in {'manual_sync', 'library_sync'})
    expected = {row[0] for row in (*OTHER_JOBS, *ON_DEMAND_JOBS)}
    assert expected <= wired, f'Jobs missing execution wiring: {sorted(expected - wired)}'


@pytest.mark.parametrize('job', [job for job in Job if job not in {
    Job.TRENDS, Job.CLEANUP, Job.ANALYTICS, Job.MODEL_HEALTH, Job.LIBRARY_TASTE, Job.ECLECTICISM,
}])
def test_scheduler_records_each_admitted_job(executions, job):
    import logging
    import threading
    from yt_playlist.rec.worker_dispatch import PendingDispatch

    jobs = PendingJobs()
    jobs.merge(job, {'one'} if job == Job.ARTWORK else True)
    commands = SimpleNamespace(
        evidence=lambda **kwargs: {}, retention=lambda: float('inf'), playback=lambda: 0,
        ratings=lambda: set(), taste=lambda: False, prepare=lambda: False, full_due=lambda: True, rebuild=lambda: None,
        modes=lambda: None, bundles=lambda: None, content_changed=lambda: None, home=lambda: False,
        poll_tv=lambda: None, choices=lambda: False, artwork=lambda payload: None,
        stories=lambda: False, tv=lambda: (False, False), groups=lambda: None)
    dispatch = PendingDispatch(jobs.retry, commands,
        lock=threading.Lock(), checkpoint=lambda: None,
        schedule=lambda **kwargs: None,
        clock=lambda: 100, logger=logging.getLogger(__name__), execute=executions.run)
    batch = jobs.drain()
    list(dispatch.steps(batch))
    if Job.GROUPS in batch:
        dispatch.groups()
    assert [row['job'] for row in executions.records()] == [job.value]


@pytest.mark.parametrize('kind', ['trends', 'cleanup', 'analytics', 'model_health', 'library_taste', 'eclecticism'])
@pytest.mark.parametrize('fail', [False, True])
def test_projection_records_before_its_error_handler(executions, monkeypatch, kind, fail):
    import logging
    from yt_playlist.rec import maintenance
    from yt_playlist.rec.maintenance import Projections

    monkeypatch.setattr(maintenance, 'inputs', lambda *args: (1, 2, True))
    def calculate(*args):
        if fail:
            raise ValueError('handled by projection')
        return {}
    projections = Projections(None, lambda: 1, logging.getLogger(__name__), accepting=lambda: True,
        schedule=lambda _: True, execute=calculate, worker_run=executions.track)
    projections.run(kind)
    row, = executions.records()
    assert row['job'] == kind
    assert row['status'] == ('failed' if fail else 'completed')


@pytest.mark.parametrize('outcome', ['completed', 'failed', 'deferred', 'not_due'])
def test_rank_pool_runs_report_handled_outcomes_without_changing_retries(
        executions, store, monkeypatch, outcome):
    from yt_playlist.composition import pool_composition
    from yt_playlist.rec.rec_worker import RecWorker
    from yt_playlist.web.context import Ctx

    ctx = Ctx(store=store, client_provider=lambda: {}, now_fn=lambda: 1000., templates=None, jobs=None)
    ctx.work.executions = executions
    worker = RecWorker(ctx)
    monkeypatch.setattr(worker, '_schedule', lambda **kwargs: None)
    if outcome == 'not_due':
        worker.jobs.retry[Job.BUNDLES].retry_at = float('inf')
    result = object() if outcome == 'completed' else None
    def prepare(*args, **kwargs):
        if outcome == 'failed':
            raise ValueError('Retain the last published pools')
        return result
    monkeypatch.setattr(pool_composition, 'scheduled', prepare)

    assert ctx.work.run_worker(Job.BUNDLES, worker._refresh_bundles) is result
    rows = executions.records()
    if outcome == 'not_due':
        assert rows == []
    else:
        row, = rows
        assert row['job'] == 'bundles'
        assert row['status'] == outcome
    state = worker.jobs.retry[Job.BUNDLES]
    assert state.failures == int(outcome == 'failed')
    assert state.deferrals == int(outcome == 'deferred')


@pytest.mark.parametrize('fail', [False, True])
def test_retention_records_failure_even_when_it_continues_other_cleanup(executions, monkeypatch, fail):
    import logging
    from yt_playlist.rec.retention_maintenance import Retention

    def cleanup():
        if fail:
            raise OSError('cleanup failed')
        return 7
    retention = Retention(None, lambda: 1, logging.getLogger(__name__),
        execute=lambda name, target: target(), monotonic=lambda: 1, worker_run=executions.track)
    monkeypatch.setattr(retention, '_run', lambda: retention._step('cleanup', cleanup))
    assert executions.run('retention', retention.run) == (None if fail else 7)
    row, = executions.records()
    assert row['status'] == ('failed' if fail else 'completed')


def test_skipped_and_idle_windows_write_no_phase_records(tmp_path):
    clock = SimpleNamespace(wall=100.0, elapsed=0.0)
    appended = []
    ledger = WorkerLedger(tmp_path / 'workers')
    orig_append = ledger.append
    ledger.append = lambda rec: (appended.append(rec), orig_append(rec))[1]
    executions = WorkerExecutions(
        ledger, now=lambda: clock.wall, monotonic=lambda: clock.elapsed, phase_flush_interval=1.0,
    )

    clock.elapsed = 10.0
    executions.run('playback_feedback', lambda: 0, skip_empty=True)
    assert appended == []

    clock.elapsed = 20.0
    executions.observe()
    assert appended == []

    clock.elapsed = 30.0
    def work():
        clock.elapsed = 30.5
        return 2
    executions.run('playback_feedback', work, skip_empty=True)
    # Zero-duration completed run also avoids empty phase records.
    clock.elapsed = 35.0
    executions.run('playback_feedback', lambda: 1, skip_empty=True)
    clock.elapsed = 37.0
    executions.observe()
    kinds = [rec.get('kind') or rec.get('job') for rec in appended]
    assert 'playback_feedback' in kinds
    phases = [rec for rec in appended if rec.get('kind') == 'phases']
    assert phases and all(rec['jobs'] for rec in phases)
