"""Recommendation work follows its clock while evidence continues independently."""
import logging
from types import SimpleNamespace

from yt_playlist.core.activity import Activity
from yt_playlist.core.worker_coordinator import Again
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.web.context import Ctx


def test_observation_application_does_not_schedule_recommendations(monkeypatch):
    from yt_playlist.composition import playback_feedback

    class UnexpectedWorker:
        def __getattr__(self, name):
            raise AssertionError(f'Evidence application consulted recommendation worker: {name}')

    work, drained = Activity(), []
    ctx = SimpleNamespace(store=object(), work=work, rec_worker=UnexpectedWorker(),
                          logger=logging.getLogger(__name__))

    def drain(store, *, rating_confirmed):
        drained.append(store)
        return 8

    monkeypatch.setattr(playback_feedback, 'drain', drain)
    try:
        # The next evidence batch may run immediately. No recommendation job joins it.
        assert Ctx._apply_observations(ctx) == Again(0)
        assert drained == [ctx.store]
    finally:
        work.close_admission()
        try:
            assert work.wait(5)
        finally:
            work.coordinator.shutdown()
            assert work.coordinator.join(5)


def test_metadata_changes_wait_for_scheduled_grooming(file_backed_store, monkeypatch):
    from yt_playlist.rec import rec_worker
    from yt_playlist.rec.worker_queue import Job

    store, clock, observations = file_backed_store, [0.], []
    work = Activity()
    work.coordinator.writer = store
    work.coordinator.clock = lambda: clock[0]
    # Register the scheduled work before starting the real coordinator.
    start = work.coordinator.start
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
    monkeypatch.setattr(rec_worker, 'MaintenanceCommands', lambda *args, **kwargs: commands)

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
        with work.coordinator._condition:
            work.coordinator._condition.notify_all()
            assert work.coordinator._condition.wait_for(
                lambda: not any(work.coordinator._reading.values())
                and not any(turn.due <= clock[0] for turn in work.coordinator._turns.values()), 5)

    try:
        monkeypatch.setattr(work.coordinator, 'start', start)
        start()
        clock[0] = 3
        run_due()  # Startup pass.
        assert len(observations) == 1
        for seconds in (10, 60, 180, 899):
            clock[0] = seconds
            store.rec_refresh.enqueue()
            run_due()
        assert len(observations) == 1
        clock[0] = 903
        run_due()
        assert len(observations) == 2
        assert Job.FULL in observations[-1][1]
        assert {Job.RATINGS, Job.TASTE, Job.HOME} <= observations[-1][1]
    finally:
        worker.shutdown()
        work.close_admission()
        assert work.wait(5)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)
        worker.preparation.close()
