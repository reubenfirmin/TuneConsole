"""Recommendation work follows its clock while evidence continues independently."""
import logging
from types import SimpleNamespace

from yt_playlist.core.activity import Activity
from yt_playlist.core.worker_coordinator import Again
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.web.context import Ctx


def test_observation_application_does_not_schedule_recommendations(monkeypatch):
    from yt_playlist.core import playback_feedback

    class UnexpectedWorker:
        def __getattr__(self, name):
            raise AssertionError(f'Evidence application consulted recommendation worker: {name}')

    ctx = SimpleNamespace(store=object(), rec_worker=UnexpectedWorker(), logger=logging.getLogger(__name__))
    monkeypatch.setattr(playback_feedback, 'drain', lambda store: 8)
    # The next evidence batch may run immediately. No recommendation job joins it.
    assert Ctx._apply_observations(ctx) == Again(0)


def test_metadata_changes_wait_for_scheduled_grooming(file_backed_store, monkeypatch):
    from yt_playlist.library import worker_composition
    from yt_playlist.rec.worker_queue import Job

    store, clock, observations = file_backed_store, [0.], []
    work = Activity()
    work.coordinator.writer = store
    work.coordinator.clock = lambda: clock[0]
    # Drive the actual scheduler deterministically instead of waiting 15 minutes.
    monkeypatch.setattr(work.coordinator, 'start', lambda: None)
    ctx = SimpleNamespace(store=store, work=work, client_provider=dict,
        now_fn=lambda: clock[0], logger=logging.getLogger(__name__))
    worker = RecWorker(ctx)
    monkeypatch.setattr(worker, '_prepare_mix_listening', lambda: None)
    monkeypatch.setattr(worker.tasks, 'stories_due', lambda: False)
    monkeypatch.setattr(worker.preparation, 'due', lambda now: False)
    commands = SimpleNamespace(full_due=lambda dirty: store.rec_refresh.has_pending_changes(),
        groups_due=lambda *args, **kwargs: False, bundles_due=lambda: False,
        choices_due=lambda: False, tv_due=lambda dirty: False)
    monkeypatch.setattr(worker_composition, 'maintenance_commands', lambda worker: commands)

    def consume():
        observations.append((clock[0], set(worker.jobs.drain())))
        worker._running = False

    monkeypatch.setattr(worker, '_advance', consume)
    worker.start_ticker()
    # Other maintenance families are outside this controlled workload.
    for key in list(work.coordinator._turns):
        if key != 'rec: recommendation grooming':
            work.coordinator.cancel(key)

    def run_due():
        while (selected := work.coordinator._take()) is not None:
            work.coordinator._execute(*selected)

    try:
        run_due()  # Startup pass.
        assert len(observations) == 1
        for seconds in (10, 60, 180, 899):
            clock[0] = seconds
            store.rec_refresh.enqueue()
            run_due()
        assert len(observations) == 1
        clock[0] = 900
        run_due()
        assert len(observations) == 2
        assert Job.FULL in observations[-1][1]
        assert {Job.RATINGS, Job.TASTE, Job.HOME} <= observations[-1][1]
    finally:
        worker.shutdown()
        work.coordinator.shutdown()
        worker.preparation.close()
