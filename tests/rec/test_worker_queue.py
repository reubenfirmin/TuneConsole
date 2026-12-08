"""Scheduled job coalescing, independent retry clocks and shutdown.

Observations are durable FAO entries, never callbacks in this job queue. Their
FIFO, retry and restart checks live in test_choice_capture and
test_measurement_isolation; there is no 64-offer dropping limit to preserve.
"""
import logging
from types import SimpleNamespace

import pytest

from tests.test_mode_refresh_worker import scheduled
from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.core.activity import WorkClosing
from yt_playlist.core.worker_coordinator import Again
from yt_playlist.rec import maintenance, rec_worker
from yt_playlist.rec.maintenance import Projections
from yt_playlist.rec.worker_queue import Job, PendingJobs, Retry


def test_detached_batches_preserve_new_arrivals_and_bound_artwork():
    queue = PendingJobs()
    for _ in range(3):
        queue.merge(Job.FULL)
        queue.merge(Job.BUNDLES)
    queue.merge(Job.ARTWORK, range(50))
    queue.merge(Job.HOME)
    batch = queue.drain()
    assert list(batch) == [Job.FULL, Job.BUNDLES, Job.HOME, Job.ARTWORK]
    assert batch[Job.ARTWORK] == [0, 1, 2]
    queue.merge(Job.BUNDLES)
    assert queue.drain()[Job.BUNDLES] is True
    assert batch[Job.BUNDLES] is True
    remaining = []
    while queue:
        remaining.extend(queue.drain()[Job.ARTWORK])
    assert remaining == list(range(6, 40))


def test_evidence_maintenance_is_not_a_visible_model_refresh():
    queue = PendingJobs()
    queue.merge(Job.EVIDENCE_STORAGE)
    queue.merge(Job.ANALYTICS)
    assert queue and not queue.visible
    assert queue.drain() == {Job.ANALYTICS: True, Job.EVIDENCE_STORAGE: True}
    assert not queue


def test_evidence_maintenance_runs_without_home_requests_and_is_coalesced(scheduled, monkeypatch):
    from yt_playlist.rec import choice_evidence
    worker, targets = scheduled
    calls, now = [], [100]
    monkeypatch.setattr(rec_worker.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(choice_evidence, 'maintain_storage', lambda *args, **kwargs: calls.append(True))
    worker._poll_evidence_storage()
    worker._poll_evidence_storage()
    assert len(targets) == 1 and not worker.jobs.visible
    targets.pop()()
    assert calls == [True] and not worker.busy
    now[0] = 399
    worker._poll_evidence_storage()
    assert not targets
    now[0] = 400
    worker._poll_evidence_storage()
    targets.pop()()
    assert calls == [True, True]


def test_catalog_groom_poll_admits_due_batches_without_a_model_refresh(scheduled, monkeypatch):
    worker, targets = scheduled
    calls = []
    monkeypatch.setattr(rec_worker.time, 'monotonic', lambda: 100)
    monkeypatch.setattr(worker.ctx.store.tracks, 'catalog_groom_due', lambda now: True)
    monkeypatch.setattr(worker.ctx.store.tracks, 'groom_catalog_batch', lambda now: calls.append(now))
    worker._poll_catalog_groom()
    worker._poll_catalog_groom()
    assert calls == [worker.ctx.now_fn()] and not targets


def test_unavailable_catalog_provider_does_not_prevent_history_turns(scheduled, monkeypatch):
    from yt_playlist.integrations.base import IntegrationUnavailable
    from yt_playlist.rec import catalog_work_grooming
    worker, targets = scheduled
    calls = []
    monkeypatch.setattr(worker.ctx, 'client_provider', dict, raising=False)
    monkeypatch.setattr(worker.ctx.store.history, 'reconcile_spotify', lambda factory: calls.append('repair'))
    def unavailable(*args, **kwargs):
        calls.append('provider')
        raise IntegrationUnavailable('youtube', 'Unavailable', 1000)
    monkeypatch.setattr(catalog_work_grooming, 'run_one', unavailable)
    for _ in range(2):
        worker._reconcile_history()
        assert worker._catalog_work_turn() == Again(60)
    assert calls == ['repair', 'provider', 'repair', 'provider']
    assert not targets  # Evidence repair never wakes recommendation grooming.


@pytest.mark.parametrize('base,cap,exponent_cap,expected', [
    (2, 30, 4, [2, 4, 8, 16, 30, 30, 30]),
    (5, 300, 6, [5, 10, 20, 40, 80, 160, 300]),
])
def test_retry_windows_preserve_model_and_projection_backoff(base, cap, exponent_cap, expected):
    state = Retry()
    actual = [state.failed(100, base=base, cap=cap, exponent_cap=exponent_cap) for _ in expected]
    assert actual == expected and state.retry_at == 100 + expected[-1] and state.dirty
    state.succeeded()
    assert state.failures == 0 and state.retry_at == 0 and not state.dirty


def test_direct_rebuild_hands_scheduled_continuations_to_one_runner(scheduled, monkeypatch):
    worker, targets = scheduled
    calls = []
    def rebuild():
        calls.append('full')
        worker._schedule(full=False, ratings=True, home=True, stories=True)
        worker.trigger_artist_images([4, 3, 2, 1])
    monkeypatch.setattr(worker, '_do_rebuild', rebuild)
    monkeypatch.setattr(worker.tasks, 'ratings', lambda: calls.append('ratings') or set())
    monkeypatch.setattr(worker.tasks, 'home', lambda: calls.append('home') or False)
    monkeypatch.setattr(worker.tasks, 'artwork', lambda ids: calls.append(tuple(ids)))
    monkeypatch.setattr(worker.tasks, 'stories', lambda: calls.append('stories') or False)
    worker.rebuild()
    assert len(targets) == 1
    targets.pop()()
    assert calls == ['full', 'ratings', 'home', (1, 2, 3), 'stories', (4,)]
    assert not worker.busy and not worker.work.active and not worker.jobs


def test_arrival_during_a_job_joins_the_same_scheduled_pass(scheduled, monkeypatch):
    worker, targets = scheduled
    calls = []
    def ratings():
        calls.append('ratings')
        worker._schedule(full=False, home=True)
        assert worker.busy
        return set()
    monkeypatch.setattr(worker.tasks, 'ratings', ratings)
    monkeypatch.setattr(worker.tasks, 'home', lambda: calls.append('home') or False)
    worker._schedule(full=False, ratings=True)
    assert len(targets) == 1
    targets.pop()()
    assert calls == ['ratings', 'home'] and not targets and not worker.busy


def test_model_backoff_does_not_delay_other_scheduled_jobs(scheduled, monkeypatch):
    worker, targets = scheduled
    now, calls = [100], []
    monkeypatch.setattr(rec_worker.time, 'monotonic', lambda: now[0])
    def fail():
        worker.jobs.retry[Job.FULL].started(now[0])
        calls.append('full')
        raise RuntimeError('temporary model failure')
    monkeypatch.setattr(worker, '_do_rebuild', fail)
    monkeypatch.setattr(worker.tasks, 'ratings', lambda: calls.append('rating') or set())
    for moment in (100, 159, 160):
        now[0] = moment
        worker._schedule(full=True, ratings=True)
        targets.pop()()
    assert calls == ['rating', 'full', 'rating', 'rating', 'full']
    assert worker.jobs.retry[Job.FULL].dirty
    assert worker.jobs.retry[Job.FULL].retry_at == 220


@pytest.mark.parametrize('bundles_pending', [False, True])
@pytest.mark.parametrize('arrives_during_refresh', [False, True])
def test_preparation_coalesces_bundles_and_preserves_later_arrivals(
        scheduled, monkeypatch, bundles_pending, arrives_during_refresh):
    worker, targets = scheduled
    calls = []
    monkeypatch.setattr(worker.preparation, 'capture', lambda now: calls.append('capture') or True)
    monkeypatch.setattr(worker.preparation, 'fit', lambda now: False)
    def refresh():
        calls.append('bundles')
        if arrives_during_refresh and calls.count('bundles') == 1:
            worker._schedule(full=False, bundles=True)
    monkeypatch.setattr(worker, '_refresh_bundles', refresh)
    worker._schedule(full=False, prepare=True, bundles=bundles_pending)
    assert len(targets) == 1
    targets.pop()()
    assert calls == ['capture', 'bundles'] + (['bundles'] if arrives_during_refresh else [])
    assert not targets and not worker.jobs and not worker.busy


def test_prepared_bundles_survive_a_failed_model_fit(scheduled, monkeypatch):
    worker, targets = scheduled
    calls = []
    monkeypatch.setattr(worker.preparation, 'capture', lambda now: calls.append('capture') or True)
    monkeypatch.setattr(worker.preparation, 'fit', lambda now: False)
    monkeypatch.setattr(worker.preparation, 'full_due', lambda now: True)
    def fail():
        calls.append('full')
        raise RuntimeError('Model fit failed after preparation')
    monkeypatch.setattr(worker, '_do_rebuild', fail)
    monkeypatch.setattr(worker, '_refresh_bundles', lambda: calls.append('bundles'))
    worker._schedule(full=True, prepare=True, bundles=True)
    targets.pop()()
    assert calls == ['capture', 'full', 'bundles']
    assert worker.jobs.retry[Job.FULL].dirty and not worker.busy


def test_deferred_builds_back_off_without_becoming_failures():
    state = Retry()
    deadlines = []
    for _ in range(6):
        state.deferred(100)
        deadlines.append(state.retry_at)
    assert deadlines == [105, 110, 120, 140, 160, 160]
    assert state.failures == 0 and state.dirty
    state.succeeded()
    assert state.deferrals == 0 and not state.dirty


@pytest.mark.parametrize('outcome', ['succeeded', 'deferred', 'failed'])
def test_learning_retry_interval_survives_every_outcome(outcome):
    state = Retry(minimum_interval=60)
    state.started(100)
    if outcome == 'succeeded':
        state.succeeded()
    else:
        getattr(state, outcome)(115)
    assert state.retry_at == 160 and state.dirty is (outcome != 'succeeded')


def test_projection_admission_releases_rejected_jobs(file_backed_store, monkeypatch):
    store = file_backed_store
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    monotonic = 100
    monkeypatch.setattr(maintenance, 'time', SimpleNamespace(monotonic=lambda: monotonic))
    scheduled_kinds, accepting = [], False
    expected = {'trends': True, 'cleanup': True, 'analytics': True, 'library_taste': True, 'eclecticism': True}
    def schedule(kinds):
        scheduled_kinds.append(dict(kinds))
        return accepting
    def execute(label, prepare, *args):
        return prepare(*args) if label == 'library_taste summary' else {}
    projections = Projections(store, lambda: 100, logging.getLogger(__name__), accepting=lambda: True,
                              schedule=schedule, execute=execute)
    projections.poll()
    assert scheduled_kinds == [expected] and not projections.active
    accepting = True
    projections.poll()
    assert scheduled_kinds == [expected, expected] and projections.active == set(expected)
    summary = projections.run('library_taste')
    assert summary is not None and store.rec_proposals.library_taste_summary() == summary
    assert projections.active == {'trends', 'cleanup', 'analytics', 'eclecticism'}
    monotonic += 31
    projections.poll()
    assert scheduled_kinds == [expected, expected]
    projections.run('trends')
    assert projections.active == {'cleanup', 'analytics', 'eclecticism'} and projections.completed['trends'][-1]


def test_shutdown_cancels_disposable_jobs_and_rejects_rebuild(scheduled, monkeypatch):
    worker, _ = scheduled
    calls = []
    for job in Job:
        worker.jobs.merge(job, {1} if job == Job.ARTWORK else True)
        worker.jobs.retry[job].dirty = True
    monkeypatch.setattr(worker, '_do_rebuild', lambda: calls.append('rebuild'))
    worker.shutdown()
    worker.rebuild()
    worker._groom()
    worker.projections.poll()
    assert not calls and not worker.jobs and not worker.busy
    assert not any(state.dirty for state in worker.jobs.retry.values())


def test_application_cancellation_releases_new_jobs(scheduled, monkeypatch):
    worker, _ = scheduled
    calls = []
    def ratings():
        worker._schedule(full=False, home=True)
        worker.work.close_admission()
        raise WorkClosing('application shutdown')
    monkeypatch.setattr(worker.tasks, 'ratings', ratings)
    monkeypatch.setattr(worker.tasks, 'home', lambda: calls.append('home'))
    worker._schedule(full=False, ratings=True)
    for _ in range(10):
        worker._advance()
        if not worker._running:
            break
    assert not calls and not worker.jobs and not worker.busy and not worker.work.active
    assert not worker._running and not any(state.dirty for state in worker.jobs.retry.values())
