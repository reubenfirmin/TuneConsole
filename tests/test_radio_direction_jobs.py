"""Ordinary stream events retain useful work and publish independently."""
from copy import deepcopy
import random
import threading
from types import SimpleNamespace

import pytest

from yt_playlist.core.activity import Activity
from yt_playlist.core.domain_lock import DomainLock
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.rec.radio_policy import RadioPolicy
from yt_playlist.rec.radio_restored import RestoredCandidates
from yt_playlist.rec.radio_tuning import DEFAULTS
from yt_playlist.web.radio_direction_jobs import RadioDirectionJobs
from yt_playlist.web.radio_listening import RadioListening
from yt_playlist.web.radio_state import Phase, Session


def session():
    tracks = [dict(key=str(i), video_id=str(i), title=str(i), artist=f'Artist {i}')
              for i in range(200)]

    def pick(history, excluded=(), **_kwargs):
        used = set(excluded) | {track['key'] for track in history}
        return next((track for track in tracks if track['key'] not in used), None)

    candidates = SimpleNamespace(next_track=pick,
        direction_anchor=lambda history, anchors, **kwargs: pick(history + anchors, **kwargs),
        cluster_for=lambda track: 'local', modes={}, tuning=dict(DEFAULTS),
        retain=lambda tracks: None, rng=random.Random(3))
    menu = RadioDirections(candidates, tracks[0])
    menu.update(tracks[:1], [], 0)
    queue = [tracks[0], *menu.slots[menu.active]['tracks'][:2]]
    s = Session(candidates, 'Test', phase=Phase.PLAYING,
                tracks=queue, heard=tracks[:1],
                position=0, furthest=0, transition=3, directions=menu)
    listening = RadioListening(None, RadioPolicy(None, lambda: 10.),
                               DomainLock('Radio test state', reentrant=True), lambda: 10.)
    return s, listening


@pytest.mark.parametrize('count', [1, 2, 3])
def test_sequential_replacements_share_one_draw_and_opening_groups(monkeypatch, count):
    s, listening = session()
    s.directions.active = 2
    s.candidates.can_route_streams = True
    work = Activity()
    openings, draws, published = [], [], []
    slots = [0, 1, 3][:count]
    complete = threading.Event()

    def sample(roles, size):
        draws.append((set(roles), size))
        return ['nearby', 'distant', 'adjacent'][:size]

    def guide(history, anchor, excluded, *, distant, avoid_entries, **options):
        openings.append((distant, set(avoid_entries)))
        return lambda sequence, target, feedback, blocked, *_: s.candidates.next_track(sequence, blocked)

    monkeypatch.setattr('yt_playlist.rec.radio_directions.random.sample', sample)
    s.candidates.streams = SimpleNamespace(stream_bridge=guide)

    def published_stream(current, slot):
        published.append(slot)
        if not current.directions.pending:
            complete.set()

    jobs = RadioDirectionJobs(work, listening, lambda current: current is s, published_stream)
    try:
        jobs.request(s, slots=slots, force=True, defer_replacements=True)
        jobs.request(s, slots=slots, defer_replacements=True)
        assert draws == [({'adjacent', 'nearby', 'distant'}, count)]
        assert not published
        jobs.release_replacements(s)
        assert complete.wait(5)
        assert work.wait(5)
        assert published == slots
        assert openings == [(False, set()), (True, {'local'})][:count]
        assert len(draws) == 1
        assert all('role' not in branch and len(branch['tracks']) == 6
                   for branch in s.directions.public([], transition=s.transition))
    finally:
        jobs.cancel(s)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_single_stream_uses_ordinary_policy_without_calculating_other_streams(monkeypatch):
    s, listening = session()
    menu = s.directions
    original = deepcopy(menu.slots)

    def no_alternatives(*args, **kwargs):
        pytest.fail('Active refill must not calculate alternatives')

    monkeypatch.setattr(s.candidates, 'direction_anchor', no_alternatives)
    active = listening.prepare_direction(s, 0, cancelled=lambda: False)
    assert listening.publish_direction(s, active)
    assert menu.slots[0]['id'] == original[0]['id']
    assert len(menu.slots[0]['tracks']) == 6
    assert menu.slots[1:] == original[1:]

    monkeypatch.undo()
    original_active = deepcopy(menu.slots[0])
    inactive = listening.prepare_direction(s, 3, cancelled=lambda: False)
    assert listening.publish_direction(s, inactive)
    assert menu.slots[0] == original_active
    assert menu.slots[3]['id'] != original[3]['id']
    assert menu.decay == {1: 5, 2: 4, 3: 6}


@pytest.mark.parametrize('held_slot', [0, 3])
def test_each_job_publishes_while_other_is_held_and_keeps_work_after_playback(
        monkeypatch, held_slot):
    s, listening = session()
    work = Activity()
    entered, release = threading.Event(), threading.Event()
    other_published, held_published = threading.Event(), threading.Event()
    observed = []
    prepare = listening.prepare_direction
    held_once = False

    def held(session, slot, **kwargs):
        nonlocal held_once
        # Hold a *completed calculation*, so the subsequent playback event
        # changes its evidence before its independent writer publication.
        result = prepare(session, slot, **kwargs)
        if slot == held_slot and not held_once:
            held_once = True
            entered.set()
            assert release.wait(5)
        return result

    def published(session, slot):
        assert work.coordinator.writing
        observed.append((slot, session.transition,
                         [track['key'] for track in session.directions.slots[slot]['tracks']]))
        (held_published if slot == held_slot else other_published).set()

    monkeypatch.setattr(listening, 'prepare_direction', held)
    jobs = RadioDirectionJobs(work, listening, lambda current: current is s, published)
    try:
        jobs.request(s)
        assert entered.wait(5)
        assert other_published.wait(5)
        assert not held_published.is_set()
        assert s.directions.pending.get(held_slot)

        def advance():
            with listening.lock:
                s.heard.append(s.tracks[1])
                s.position = s.furthest = 1
                s.transition += 1
                # New feedback is next-pass evidence, not a stale-result veto.
                s.directions.feedback['new-feedback'] = 1.
            jobs.request(s)

        work.command(advance)
        release.set()
        assert held_published.wait(5)
        completed = next(row for row in observed if row[0] == held_slot)
        assert completed[1] == 4
        assert s.heard[-1]['key'] not in completed[2]
        assert completed[2], 'Useful completed songs must survive a newer listen'
    finally:
        release.set()
        jobs.cancel(s)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_queue_growth_is_an_ordinary_refill_input_and_preserves_saved_prefix():
    s, listening = session()
    s.transition = 0
    initial = listening.prepare_direction(s, 0, cancelled=lambda: False)
    # The ordinary queue owner commits another successor after planning read it.
    committed = s.directions.slots[0]['tracks'][2]
    s.tracks.append(committed)
    assert listening.publish_direction(s, initial)
    assert s.directions.slots[0]['tracks'][:3] == s.tracks[1:]
    assert len(s.directions.slots[0]['tracks']) == 6


def test_committed_later_occurrence_of_heard_song_survives_publication():
    s, listening = session()
    repeated = s.tracks[0]
    s.tracks.append(repeated)
    result = listening.prepare_direction(s, 0, cancelled=lambda: False)
    assert listening.publish_direction(s, result)
    assert s.directions.slots[0]['tracks'][:3] == s.tracks[1:]
    assert not listening.direction_lost_songs(s, result)


def test_already_ineligible_picker_output_settles_without_repeating_the_same_read(monkeypatch):
    s, listening = session()
    # Unknown intensity cannot qualify for Chill. A sparse/custom picker may
    # return those rows anyway; publication filters them without spinning the
    # same completed calculation until another input event arrives.
    s.candidates.tuning['energy'] = .2
    work = Activity()
    prepare = listening.prepare_direction
    calls = []
    published = threading.Event()

    def recorded(session, slot, **kwargs):
        calls.append(slot)
        return prepare(session, slot, **kwargs)

    monkeypatch.setattr(listening, 'prepare_direction', recorded)
    jobs = RadioDirectionJobs(work, listening, lambda current: current is s,
                              lambda *_: published.set())
    try:
        jobs.request(s, force=True, slots=[3])
        assert published.wait(5)
        assert work.wait(5)
        assert calls == [3]
        assert not s.directions.slots[3]['tracks']
        assert not s.directions.pending
        assert not s.directions_worker_active
    finally:
        jobs.cancel(s)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_completed_offer_cannot_overwrite_a_stream_the_listener_just_selected():
    s, listening = session()
    result = listening.prepare_direction(s, 3, cancelled=lambda: False)
    chosen = deepcopy(s.directions.slots[3])
    s.directions.activate(chosen['id'])
    assert not listening.publish_direction(s, result)
    assert s.directions.slots[3] == chosen


def test_forced_single_stream_replacement_reserves_other_issued_heads():
    s, listening = session()
    other_heads = {branch['tracks'][0]['key'] for slot, branch in enumerate(s.directions.slots)
                   if slot != 3}
    result = listening.prepare_direction(s, 3, force=True, cancelled=lambda: False)
    assert result.planned.slots[3]['tracks'][0]['key'] not in other_heads
    assert len(result.planned.slots[3]['tracks']) == 6


def test_known_artist_fallback_does_not_trigger_another_refill():
    s, listening = session()
    result = listening.prepare_direction(s, 3, force=True, cancelled=lambda: False)
    tracks = result.planned.slots[3]['tracks']
    tracks[0]['artist'] = s.directions.slots[s.directions.active]['tracks'][0]['artist']
    assert listening.publish_direction(s, result) == (3,)
    assert s.directions.slots[3]['tracks'] == tracks


@pytest.mark.parametrize('held_slot', [0, 3], ids=['active-publishes-last', 'alternative-publishes-last'])
@pytest.mark.parametrize('collision', ['recording', 'collaborator'])
def test_independent_head_conflict_keeps_saved_prefix_and_refills_useful_tail(monkeypatch, held_slot, collision):
    s, listening = session()
    work = Activity()
    both_prepared = threading.Barrier(2)
    release, first_published, settled = threading.Event(), threading.Event(), threading.Event()
    prepare = listening.prepare_direction
    shared = dict(key='199', video_id='199', title='199', artist='Artist 199')
    competing = shared
    if collision == 'collaborator':
        shared.update(artist_ids=[199, 197])
        competing = dict(key='198', video_id='198', title='198', artist='Duo', artist_ids=[198, 197])
    # The committed app queue is authoritative even when an alternative was
    # calculated before its new active head became visible in the stream menu.
    s.tracks[1] = shared
    calls, useful, snapshots = {}, [], []

    def completed(session, slot, **kwargs):
        result = prepare(session, slot, **kwargs)
        calls[slot] = calls.get(slot, 0) + 1
        if calls[slot] == 1:
            if slot == 3:
                result.planned.slots[slot]['tracks'][0] = competing
                useful.extend(track['key'] for track in result.planned.slots[slot]['tracks'][1:])
            # Both detached results exist before either publishes. This tests
            # the real publication boundary without relying on thread timing.
            both_prepared.wait(5)
            if slot == held_slot:
                assert release.wait(5)
        return result

    def published(session, slot):
        heads = [branch['tracks'][0]['key'] for branch in session.directions.slots
                 if branch and branch['tracks']]
        snapshots.append(heads)
        if slot != held_slot:
            first_published.set()
        if not session.directions.pending:
            settled.set()

    monkeypatch.setattr(listening, 'prepare_direction', completed)
    jobs = RadioDirectionJobs(work, listening, lambda current: current is s, published)
    try:
        jobs.request(s, force=True, slots=[0, 3])
        assert first_published.wait(5)
        release.set()
        assert settled.wait(5)
        assert all(len(heads) == len(set(heads)) == 4 for heads in snapshots)
        assert s.directions.slots[0]['tracks'][:2] == s.tracks[1:]
        alternative = s.directions.slots[3]['tracks']
        assert len(alternative) == 6
        assert alternative[0]['key'] != competing['key']
        assert set(useful).issubset(track['key'] for track in alternative)
        assert calls[3] == 2
        assert s.heard == [s.tracks[0]], 'Conflict repair needs no new playback event'
    finally:
        release.set()
        jobs.cancel(s)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_song_heard_during_replacement_publishes_useful_rest_then_replenishes(monkeypatch):
    s, listening = session()
    work = Activity()
    held, release, settled = threading.Event(), threading.Event(), threading.Event()
    prepare = listening.prepare_direction
    heard_later = dict(key='199', video_id='199', title='199', artist='Artist 199')
    completed, calls = [], 0

    def hold_first(session, slot, **kwargs):
        nonlocal calls
        result = prepare(session, slot, **kwargs)
        if slot == 3:
            calls += 1
            if calls == 1:
                result.planned.slots[slot]['tracks'][0] = heard_later
                held.set()
                assert release.wait(5)
        return result

    def published(session, slot):
        if slot == 3:
            branch = session.directions.slots[slot]
            completed.append([track['key'] for track in branch['tracks']])
            if slot not in session.directions.pending:
                settled.set()

    monkeypatch.setattr(listening, 'prepare_direction', hold_first)
    jobs = RadioDirectionJobs(work, listening, lambda current: current is s, published)
    try:
        jobs.request(s)
        assert held.wait(5)
        # This song was absent from the old offer, so its ordinary event could
        # not invalidate that visible offer before the new calculation arrived.
        assert heard_later['key'] not in {track['key'] for track in s.directions.slots[3]['tracks']}
        work.command(lambda: s.heard.append(heard_later))
        release.set()
        assert settled.wait(5)
        assert len(completed[0]) == 5 and len(completed[-1]) == 6
        assert set(completed[0]).issubset(completed[-1])
        assert all(heard_later['key'] not in tracks for tracks in completed)
        assert calls == 2
    finally:
        release.set()
        jobs.cancel(s)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_failed_preparation_keeps_previous_offer_and_clears_pending(monkeypatch):
    s, listening = session()
    before = deepcopy(s.directions.slots)
    work, settled = Activity(), threading.Event()
    prepare = listening.prepare_direction

    def failed(session, slot, **kwargs):
        if slot == 3:
            raise RuntimeError('Temporary catalog read failure')
        return prepare(session, slot, **kwargs)

    monkeypatch.setattr(listening, 'prepare_direction', failed)
    jobs = RadioDirectionJobs(work, listening, lambda current: current is s,
                              lambda session, slot: None)
    finish = jobs._finish

    def finished(*args):
        result = finish(*args)
        if not s.directions.pending:
            settled.set()
        return result

    monkeypatch.setattr(jobs, '_finish', finished)
    try:
        jobs.request(s)
        assert settled.wait(5)
        assert s.directions.slots[3] == before[3]
        assert not s.directions.pending
        assert not s.directions_pending
    finally:
        jobs.cancel(s)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_initial_routing_does_not_load_restored_candidates_on_writer():
    s, listening = session()
    restored = RestoredCandidates(None, lambda: 10., {'tuning': DEFAULTS},
        lambda *args, **kwargs: pytest.fail('Routing cannot load the candidate model'))
    s.candidates = restored
    s.directions = RadioDirections(restored, s.tracks[0])
    assert listening.direction_requests(s) == [0, 1, 2, 3]
    assert not restored.model_ready


def test_retry_preserves_force_flag_and_notifies_when_pending_clears(monkeypatch):
    s, listening = session()
    work = Activity()
    s.directions.filling = False
    prepare = listening.prepare_direction
    seen_force = []
    notified = threading.Event()
    settled = threading.Event()

    def flaky(current, slot, *, force=False, **kwargs):
        if slot == 2:
            seen_force.append(force)
            if len(seen_force) == 1:
                raise RuntimeError('transient slot 2 failure')
            return prepare(current, slot, force=force, **kwargs)
        if slot == 3:
            raise RuntimeError('permanent slot 3 failure')
        return prepare(current, slot, force=force, **kwargs)

    monkeypatch.setattr(listening, 'prepare_direction', flaky)
    jobs = RadioDirectionJobs(work, listening, lambda current: current is s,
                              lambda current, slot: None, notify=notified.set)
    orig_finish = jobs._finish

    def wrapped_finish(*args, **kwargs):
        res = orig_finish(*args, **kwargs)
        if not s.directions.pending:
            settled.set()
        return res

    monkeypatch.setattr(jobs, '_finish', wrapped_finish)
    try:
        jobs.request(s, force=True, slots=[2, 3])
        assert settled.wait(5)
        assert seen_force == [True, True]
        assert notified.is_set()
    finally:
        jobs.cancel(s)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_empty_publish_on_active_refill_releases_deferred_replacements(monkeypatch):
    s, listening = session()
    work = Activity()
    s.directions.slots[0] = None
    s.directions.slots[1] = None
    released = threading.Event()
    publish_orig = listening.publish_direction

    def publish_noop(current, result):
        if result.slot == 0:
            return ()
        res = publish_orig(current, result)
        if result.slot == 1:
            released.set()
        return res

    monkeypatch.setattr(listening, 'publish_direction', publish_noop)
    jobs = RadioDirectionJobs(work, listening, lambda current: current is s,
                              lambda current, slot: None)
    try:
        jobs.request(s, slots=[0, 1], defer_replacements=True)
        assert released.wait(5), 'Deferred REPLACEMENT lane stayed stalled after non-None empty active publish'
    finally:
        jobs.cancel(s)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_schedule_runtime_error_while_closing_cancels_lane():
    s, listening = session()

    class ClosingWork:
        accepting = False

        class coordinator:
            @staticmethod
            def cancel(_name):
                pass

        def schedule(self, *_args, **_kwargs):
            raise RuntimeError('coordinator closed')

    work = ClosingWork()
    jobs = RadioDirectionJobs(work, listening, lambda current: current is s, lambda *_: None)
    # Force _current to pass during request lock, then flip accepting before schedule.
    work.accepting = True

    def closing_schedule(*_args, **_kwargs):
        work.accepting = False
        raise RuntimeError('coordinator closed')

    work.schedule = closing_schedule
    jobs.request(s, slots=[0])
    assert not s.directions_pending
    assert not s.directions.pending
    assert not jobs._lanes


def test_active_replacing_tracks_forced_active_rebuild_only(monkeypatch):
    s, listening = session()
    work = Activity()
    entered, release = threading.Event(), threading.Event()
    unforced_done, forced_done = threading.Event(), threading.Event()
    observed_during_prepare = []
    observed_during_publish = []
    prepare = listening.prepare_direction

    def held_prepare(current, slot, **kwargs):
        if slot == 0:
            observed_during_prepare.append((bool(kwargs.get('force')), jobs.active_replacing(current)))
        result = prepare(current, slot, **kwargs)
        if slot == 0 and kwargs.get('force'):
            entered.set()
            assert release.wait(5)
        return result

    def published(current, slot):
        if slot == 0:
            observed_during_publish.append(jobs.active_replacing(current))
            (forced_done if entered.is_set() else unforced_done).set()

    monkeypatch.setattr(listening, 'prepare_direction', held_prepare)
    jobs = RadioDirectionJobs(work, listening, lambda current: current is s, published)
    try:
        # Unforced active refill does not mark the active stream as replacing.
        jobs.request(s, slots=[0], force=False)
        assert unforced_done.wait(5)
        assert not jobs.active_replacing(s)
        assert observed_during_prepare == [(False, False)]
        assert observed_during_publish == [False]

        # Forced active rebuild holds active_replacing True until publication runs.
        observed_during_prepare.clear()
        observed_during_publish.clear()
        jobs.request(s, slots=[0], force=True)
        assert entered.wait(5)
        assert jobs.active_replacing(s)
        release.set()
        assert forced_done.wait(5)
        assert not jobs.active_replacing(s)
        assert observed_during_prepare == [(True, True)]
        assert observed_during_publish == [False]
    finally:
        release.set()
        jobs.cancel(s)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)
