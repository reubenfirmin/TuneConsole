"""Distinguish retained journal arrivals from missing recurring-choice input."""
import json
import logging
from pathlib import Path
from types import SimpleNamespace

from tests.rec.test_recurring_retention import report  # noqa: F401
from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.core.activity import Activity
from yt_playlist.core.playback_feedback import drain
from yt_playlist.rec import choice_evidence, recurring_choices
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.rec.worker_tasks import ServingTasks


def test_choice_arrival_retention_and_next_worker_pass(report, request, monkeypatch):
    store, before, previous = report
    clock = [before + 86400]
    captured = clock[0]
    offer = choice_evidence.issue(store, 'radio', [
        {'id': 'quiet', 'position': 1, 'label': 'Quiet'},
        {'id': 'loud', 'position': 2, 'label': 'Loud'}], captured - 300, context={},
        recurring=recurring_choices.snapshot('radio_seed', recurring_choices.context(captured - 300, 'UTC'),
            {'quiet': {'cues': {'era:1980': 1.}}, 'loud': {'cues': {'era:2000': 1.}}}))
    choice_evidence.respond(store, offer, 'visible', captured - 250, visible=['quiet', 'loud'])

    def stage(name, fn, *args, **kwargs):
        if name == 'recurring NOW choices':
            clock[0] += 10
            choice_evidence.respond(store, offer, 'choice', clock[0], option_id='quiet')
            assert recurring_choices.publication(store) == previous
        return fn(*args, **kwargs)

    ServingTasks(SimpleNamespace(store=store, now_fn=lambda: clock[0]), stage).choices()
    pending = list(store.choice_capture.file.rows())
    before_projection = recurring_choices.publication(store)
    assert before_projection['id'] > previous['id']
    assert before_projection['document']['decisions']['radio_seed']['choices'] == 0
    applied = drain(store)
    responses = store.rec_ledger.evidence().records('response')
    now = before + 86400 + 10
    commands = MaintenanceCommands(store, lambda: now, None)
    due = commands.choices_due()
    worker = RecWorker(SimpleNamespace(store=store, now_fn=lambda: now,
        work=Activity(), logger=logging.getLogger(__name__)))
    admissions = []
    monkeypatch.setattr(worker, '_schedule', lambda **jobs: admissions.append(jobs))
    try:
        worker._groom()
    finally:
        worker.shutdown()
        worker.work.coordinator.shutdown()
        worker.preparation.close()
    tasks = ServingTasks(SimpleNamespace(store=store, now_fn=lambda: now),
                         lambda _name, fn, *args, **kwargs: fn(*args, **kwargs))
    tasks.choices()
    following = recurring_choices.publication(store)
    evidence = {
        'pending_before_projection': pending,
        'applied': applied, 'retained_responses': responses,
        'pending_after_projection': list(store.choice_capture.file.rows()),
        'previous_publication': previous['id'],
        'before_projection_publication': before_projection['id'],
        'before_projection_choices': before_projection['document']['decisions']['radio_seed']['choices'],
        'scheduled_choices_due': due,
        'scheduled_groom_admissions': admissions,
        'following_publication': following['id'],
        'following_choices': following['document']['decisions']['radio_seed']['choices'],
    }
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    (output / 'recurring-choice-journal.json').write_text(json.dumps(evidence, indent=2) + '\n')
    assert applied == len(pending) == 3, evidence
    assert len([row for row in responses if row['kind'] == 'choice']) == 1, evidence
    assert due, evidence
    assert following['id'] > before_projection['id'], evidence
    assert following['document']['decisions']['radio_seed']['choices'] == 1, evidence
    assert admissions and admissions[-1]['choices'], evidence
