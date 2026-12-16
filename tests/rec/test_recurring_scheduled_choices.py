"""Scheduled grooming consumes choices retained after a completed calculation."""
import logging
import threading
from types import SimpleNamespace

import pytest

from tests.rec.test_recurring_retention import DAY, report  # noqa: F401
from yt_playlist.core.activity import Activity
from yt_playlist.composition.playback_feedback import drain
from yt_playlist.rec import choice_evidence, recurring_choices, recurring_listening_fit
from yt_playlist.rec.rec_worker import GROOM_INTERVAL_S, RecWorker
from yt_playlist.rec.worker_tasks import ServingTasks


@pytest.mark.parametrize('arrival_stage', ['worker_stage', 'listening_fit'])
def test_scheduled_pass_consumes_retained_choice_without_event_trigger(report, monkeypatch, arrival_stage):
    store, before, previous = report
    clock = [before + DAY]
    captured = clock[0]
    offer = choice_evidence.issue(store, 'radio', [
        {'id': 'quiet', 'position': 1, 'label': 'Quiet'},
        {'id': 'loud', 'position': 2, 'label': 'Loud'}], captured - 300, context={},
        recurring=recurring_choices.snapshot('radio_seed', recurring_choices.context(captured - 300, 'UTC'),
            {'quiet': {'cues': {'era:1980': 1.}}, 'loud': {'cues': {'era:2000': 1.}}}))
    choice_evidence.respond(store, offer, 'visible', captured - 250, visible=['quiet', 'loud'])

    def arrive():
        clock[0] += 10
        choice_evidence.respond(store, offer, 'choice', clock[0], option_id='quiet')
        assert recurring_choices.publication(store) == previous

    def stage(name, fn, *args, **kwargs):
        if name == 'recurring NOW choices' and arrival_stage == 'worker_stage':
            arrive()
        return fn(*args, **kwargs)

    tasks = ServingTasks(SimpleNamespace(store=store, now_fn=lambda: clock[0]), stage)
    with monkeypatch.context() as patch:
        if arrival_stage == 'listening_fit':
            fit = recurring_listening_fit.fit

            def fit_then_arrive(*args, **kwargs):
                completed = fit(*args, **kwargs)
                arrive()
                return completed

            patch.setattr(recurring_listening_fit, 'fit', fit_then_arrive)
        tasks.choices()
    completed = recurring_choices.publication(store)
    assert completed['id'] > previous['id']
    assert completed['document']['decisions']['radio_seed']['choices'] == 0

    tick, admissions, projected = [0.], [], []
    work = Activity()
    work.coordinator.writer = store
    work.coordinator.clock = lambda: tick[0]
    work.coordinator._thread = threading.current_thread()
    monkeypatch.setattr(work.coordinator, 'start', lambda: None)
    worker = RecWorker(SimpleNamespace(store=store, work=work, client_provider=dict,
        now_fn=lambda: clock[0] + tick[0], logger=logging.getLogger(__name__)))
    schedule = worker._schedule

    def schedule_report(**jobs):
        # Isolate this report from other model families, preserving its real due
        # check, coordinator queue, dispatcher and publication path.
        admissions.append(jobs['choices'])
        return schedule(full=False, choices=jobs['choices'])

    monkeypatch.setattr(worker, '_schedule', schedule_report)

    def run_due():
        while (selected := work.coordinator._take()) is not None:
            work.coordinator._execute(*selected)
            selected[1].future.result()

    try:
        worker.start_ticker()
        for key in list(work.coordinator._turns):
            if key != 'rec: recommendation grooming':
                work.coordinator.cancel(key)
        tick[0] = 3
        run_due()
        assert admissions == [False]
        assert recurring_choices.publication(store) == completed

        # Use the ordinary projector on the coordinator. Recording/projecting
        # a choice must not trigger fitting between scheduled clock turns.
        work.schedule('captured choices', lambda: projected.append(drain(store)))
        run_due()
        assert projected == [3]
        assert not list(store.choice_capture.file.rows())
        assert len([row for row in store.rec_ledger.evidence().records('response')
                    if row['kind'] == 'choice']) == 1
        assert admissions == [False]
        assert recurring_choices.publication(store) == completed

        tick[0] += GROOM_INTERVAL_S
        run_due()
        following = recurring_choices.publication(store)
        assert admissions == [False, True]
        assert following['id'] > completed['id']
        assert following['document']['decisions']['radio_seed']['choices'] == 1

        tick[0] += GROOM_INTERVAL_S
        run_due()
        assert admissions == [False, True, False]
        assert recurring_choices.publication(store) == following
    finally:
        worker.shutdown()
        work.coordinator.shutdown()
        worker.preparation.close()
