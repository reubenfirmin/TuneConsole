"""An arrival after the captured replay time belongs to a subsequent pass."""
import json
from types import SimpleNamespace

import pytest

from tests.conftest import seed_catalog_track
from tests.rec.test_recurring_retention import report  # noqa: F401
from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.core.playback_feedback import drain
from yt_playlist.library.listening_evidence import eligible_plays
from yt_playlist.rec import choice_evidence, recurring_choices, recurring_vibe_selections
from yt_playlist.rec.worker_tasks import ServingTasks


@pytest.mark.parametrize('arrival', ['steering_control', 'completion', 'choice'])
def test_next_pass_consumes_arrival_after_the_worker_captures_time(report, arrival, record_property):
    store, before, previous = report
    clock = [before + 86400]
    captured = clock[0]
    if arrival == 'choice':
        offer = choice_evidence.issue(store, 'radio', [
            {'id': 'quiet', 'position': 1, 'label': 'Quiet'},
            {'id': 'loud', 'position': 2, 'label': 'Loud'}], captured - 300, context={},
            recurring=recurring_choices.snapshot('radio_seed', recurring_choices.context(captured - 300, 'UTC'),
                {'quiet': {'cues': {'era:1980': 1.}}, 'loud': {'cues': {'era:2000': 1.}}}))
        choice_evidence.respond(store, offer, 'visible', captured - 250, visible=['quiet', 'loud'])
        assert drain(store) == 2

        def arrive():
            choice_evidence.respond(store, offer, 'choice', clock[0], option_id='quiet')
            assert drain(store) == 1
        count = lambda doc: doc['decisions']['radio_seed']['choices']
        expected_before, expected_after = 0, 1
    elif arrival == 'completion':
        account = store.accounts.upsert_account('Listener', None, True)
        seed_catalog_track(store, 'generated', 'Generated', 'Artist', video_id='generated', duration_s=200)
        store.playlists.upsert_playlist(account, 'PLMIX', 'Generated', 1, 'mix', captured - 400)
        store.playlists.mark_generated_playlist('PLMIX')
        store.history.record_play_event(account, 'generated', 'generated', captured - 300,
                                        playlist_ytm_id='PLMIX', source_timezone='UTC')
        arrive = lambda: store.player_events.record_player_event(
            account, 'ended', 'generated', 200, 200, 'PLMIX', None, clock[0])
        count = lambda doc: doc['listening']['generated']
        expected_before, expected_after = 0, 1
    else:
        arrive = lambda: recurring_vibe_selections.record(store, 'energize', 'relax', clock[0])
        count = lambda doc: doc['vibe_selections']['choices']
        expected_before, expected_after = 2, 3
    arrivals = []

    def stage(name, fn, *args, **kwargs):
        if name == 'recurring NOW choices' and not arrivals:
            # The worker already captured its replay time before entering this
            # stage. A listener makes a normal live action while work is queued.
            clock[0] += 10
            arrive()
            arrivals.append(clock[0])
            assert recurring_choices.publication(store) == previous
        return fn(*args, **kwargs)

    tasks = ServingTasks(SimpleNamespace(store=store, now_fn=lambda: clock[0]), stage)
    tasks.choices()
    completed = recurring_choices.publication(store)
    due = MaintenanceCommands(store, lambda: clock[0], None).choices_due()
    tasks.choices()
    following = recurring_choices.publication(store)
    if arrival == 'completion':
        available = len(eligible_plays(store, captured - 86400, clock[0]))
        assert available == 1
    elif arrival == 'choice':
        available = len([row for row in store.rec_ledger.evidence().records('response')
                         if row['kind'] == 'choice' and row['opportunity_id'] == offer])
        assert available == 1
    else:
        available = len(recurring_vibe_selections.observations(store, before - 2 * 86400, clock[0]))
        assert available == 3
    # Confirm that the same ordinary worker can consume this retained evidence
    # once expiry supplies a separate refresh trigger. The defect is the missed
    # next pass, not an invalid completion fixture or an unrecorded choice.
    clock[0] = completed['document']['expires_at'] + 1
    tasks.choices()
    after_expiry = recurring_choices.publication(store)
    assert count(after_expiry['document']) == expected_after
    observed = {'arrival': arrival, 'worker_captured_at': captured, 'event_at': arrivals,
        'previous_id': previous['id'], 'completed_id': completed['id'],
        'completed_count': count(completed['document']),
        'completed_inputs': completed['document']['listening_inputs'],
        'completed_watermark': completed['document']['watermark'], 'following_due': due,
        'following_id': following['id'], 'following_count': count(following['document']),
        'available_records': available, 'after_expiry_id': after_expiry['id'],
        'after_expiry_count': count(after_expiry['document'])}
    record_property('recurring_time_capture', json.dumps(observed))
    assert arrivals and arrivals[0] > captured
    assert completed['id'] > previous['id']
    assert count(completed['document']) == expected_before
    assert count(following['document']) == expected_after, observed
    assert due, observed
