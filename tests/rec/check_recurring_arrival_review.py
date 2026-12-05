"""Consumed evidence must remain distinguishable from later Vibe arrivals."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from tests.store_fixture_support import file_consumer_store
from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.library import recurring_choice_composition
from yt_playlist.rec import recurring_choices, recurring_listening_fit, recurring_vibe_selections
from yt_playlist.rec.worker_tasks import ServingTasks


@pytest.mark.parametrize('boundary', ['before_listening_snapshot', 'after_listening_snapshot'])
def test_later_vibe_is_incorporated_by_the_following_worker_pass(
        file_consumer_store, monkeypatch, boundary, record_property):
    store = file_consumer_store
    monkeypatch.setattr(recurring_choice_composition, 'choice_timezone', lambda _: 'UTC')
    monkeypatch.setattr(recurring_vibe_selections, 'choice_timezone', lambda _: 'UTC')
    monkeypatch.setattr(recurring_vibe_selections, 'active_session', lambda *_: None)
    monkeypatch.setattr('yt_playlist.rec.choice_evidence.daily_due', lambda *_: False)
    monkeypatch.setattr('yt_playlist.rec.daily_model_selection.due', lambda *_: False)
    morning = datetime(2026, 10, 1, 7, tzinfo=timezone.utc).timestamp()
    recurring_vibe_selections.record(store, 'relax', None, morning)
    recurring_vibe_selections.record(store, 'relax', 'relax', morning + 86400)
    clock = [morning + 86400 + 600]
    tasks = ServingTasks(SimpleNamespace(store=store, now_fn=lambda: clock[0]),
                         lambda _name, fn, *args, **kwargs: fn(*args, **kwargs))
    tasks.choices()
    previous = recurring_choices.publication(store)
    assert previous['document']['vibe_selections']['choices'] == 2
    clock[0] += 86400
    owner = recurring_vibe_selections if boundary == 'before_listening_snapshot' else recurring_listening_fit
    fit = owner.fit
    arrived = []

    def fit_then_arrive(*args, **kwargs):
        completed = fit(*args, **kwargs)
        # A normal live selection occurs after this worker captured its time.
        clock[0] += 10
        recurring_vibe_selections.record(store, 'energize', 'relax', clock[0])
        arrived.append(store.player_events.steering_revision())
        assert recurring_choices.publication(store) == previous
        return completed

    monkeypatch.setattr(owner, 'fit', fit_then_arrive)
    tasks.choices()
    published = recurring_choices.publication(store)
    due = MaintenanceCommands(store, lambda: clock[0], None).choices_due()
    monkeypatch.setattr(owner, 'fit', fit)
    tasks.choices()
    following = recurring_choices.publication(store)
    actual = recurring_vibe_selections.observations(store, morning - 1, clock[0])
    observed = {'boundary': boundary, 'arrived': arrived, 'saved_choices': len(actual),
                'previous_id': previous['id'], 'published_id': published['id'],
                'published_choices': published['document']['vibe_selections']['choices'],
                'published_inputs': published['document']['listening_inputs'], 'following_due': due,
                'following_id': following['id'],
                'following_choices': following['document']['vibe_selections']['choices']}
    record_property('recurring_arrival', json.dumps(observed))
    assert arrived and len(actual) == 3
    assert published['id'] > previous['id']
    assert published['document']['vibe_selections']['choices'] == 2
    assert following['document']['vibe_selections']['choices'] == len(actual), observed
    assert due, observed
