"""Targeted regressions for #2459 (On Air streams losing their generation and truncating short)."""
from copy import deepcopy
import gc
import random
import threading
from types import SimpleNamespace

from yt_playlist.core import file_paths
from yt_playlist.core.activity import Activity
from yt_playlist.core.worker_coordinator import BACKGROUND, WorkerCoordinator
from yt_playlist.rec import group_roots, radio_candidates
from yt_playlist.rec.radio_directions import DEPTH, RadioDirections
from yt_playlist.rec.radio_restored import RestoredCandidates
from yt_playlist.rec.radio_tuning import DEFAULTS
from yt_playlist.web.radio_direction_jobs import RadioDirectionJobs
from tests.test_radio_direction_jobs import session as direction_session
from tests.test_radio_prepared_projection import catalog_track, publish_bundles


def _generation_ids(store):
    return [row[0] for row in store.conn.execute(
        'SELECT id FROM recommendation_generations ORDER BY id').fetchall()]


def test_2459_worker_built_radio_session_retains_generation_across_rebuild_and_retention(store):
    t1 = catalog_track(store, 'vid-2459-a')[0]
    t2 = catalog_track(store, 'vid-2459-b')[0]
    bundles = {'all': {'wheelhouse': [t1, t2]}, '_radio': {'members': {'all': [t1['key'], t2['key']]}}}
    g1 = publish_bundles(store, bundles, 1000)
    coord = WorkerCoordinator(store)
    plan = None
    try:
        restored = RestoredCandidates(store, lambda: 1000.0, {}, radio_candidates.RadioCandidates, initial_queue=True)
        model = coord.call(restored.planning_model, name='radio_stream_replacement', priority=BACKGROUND)
        assert model.prepared.generation == g1
        pending_dir = file_paths.root_for_database(store._db_path, store._evidence_key, 'recommendations') / '.pending'
        assert len(list(pending_dir.glob('*.lock'))) == 1
        roots = store.conn.execute(
            'SELECT evidence_roots FROM recommendation_generations WHERE id=?', (g1,)).fetchone()[0]
        assert 'pending' in roots

        # Apply 15% Chill tuning on a worker thread and release the original RestoredCandidates wrapper.
        plan = coord.call(lambda: restored.for_tuning({'comfort': 0.5, 'theme': 0.5, 'energy': 0.15}),
                          name='radio_tuning', priority=BACKGROUND)
        del restored, model
        gc.collect()

        # Publish a new generation and run both managed-file cleanup and derived-history retirement.
        g2 = publish_bundles(store, bundles, 2000)
        assert g2 != g1
        coord.call(lambda: store.retention.maintain_managed_files(2001), name='retention_files', priority=BACKGROUND)
        coord.call(lambda: group_roots.maintain_retention(store), name='retention_roots', priority=BACKGROUND)

        # Active session's generation and lock file must both survive rebuild + retention.
        assert _generation_ids(store) == [g1, g2]
        assert len(list(pending_dir.glob('*.lock'))) == 1

        # Refreshing exclusions multiple times inside one planning_read on a worker must hit the cache once.
        calls = []
        orig_exclusions = plan.inputs.exclusions

        def counted_exclusions(reader, now):
            calls.append(now)
            return orig_exclusions(reader, now)

        plan.inputs.exclusions = counted_exclusions

        def check_planning_read():
            with plan.prepared.planning_read():
                plan.refresh_exclusions(2002)
                plan.refresh_exclusions(2002)
                plan.refresh_exclusions(2002)

        coord.call(check_planning_read, name='radio_preview_refill', priority=BACKGROUND)
        assert len(calls) == 1

        # Closing the session releases its pending root through the writer queue so cleanup can retire g1.
        coord.call(plan.close, name='radio_stop', priority=BACKGROUND)
        plan = None
        coord.call(lambda: group_roots.maintain_retention(store), name='retention_after_close', priority=BACKGROUND)
        assert _generation_ids(store) == [g2]
        assert not list(pending_dir.glob('*.lock'))
    finally:
        if plan is not None:
            plan.close()
        coord.shutdown()
        assert coord.join(5)


def test_2459_relaxed_fallback_excludes_other_stream_heads_before_sharing():
    tracks = [dict(key=str(i), video_id=str(i), title=str(i), artist=f'Artist {i}') for i in range(12)]
    anchor_calls = []

    def anchor(history, other_anchors, *, excluded=(), allow_relax=True, hard_excluded=None, **_kwargs):
        anchor_calls.append((allow_relax, frozenset(excluded), frozenset(hard_excluded or ())))
        if not allow_relax:
            return None
        used = set(excluded) | {t['key'] for t in history}
        return next((t for t in tracks if t['key'] not in used), None)

    def next_track(history, *, excluded=(), allow_relax=True, **_kwargs):
        if not allow_relax:
            return None
        used = set(excluded) | {t['key'] for t in history}
        return next((t for t in tracks if t['key'] not in used), None)

    candidates = SimpleNamespace(next_track=next_track, direction_anchor=anchor,
        cluster_for=lambda _t: 'local', modes={}, tuning=dict(DEFAULTS),
        retain=lambda _tracks: None, rng=random.Random(7))
    menu = RadioDirections(candidates, tracks[0])
    menu.update(tracks[:1], [], 0)
    heads = [branch['tracks'][0]['key'] for branch in menu.slots]
    assert len(heads) == len(set(heads)) == 4
    assert all(len(branch['tracks']) == DEPTH for branch in menu.slots)
    # Relaxed alternative anchor attempts must have excluded existing heads first.
    relaxed_calls = [call for call in anchor_calls if call[0]]
    assert any(heads[0] in excluded for _, excluded, _ in relaxed_calls)


def test_2459_trimmed_alternative_stream_refills_to_six_even_when_tail_repeats_artist(monkeypatch):
    s, listening = direction_session()
    work = Activity()
    settled = threading.Event()
    prepare = listening.prepare_direction
    calls = []
    other_heads = [s.directions.slots[slot]['tracks'][0] for slot in (0, 1, 2)]

    def colliding_once(current, slot, **kwargs):
        result = prepare(current, slot, **kwargs)
        if slot == 3:
            calls.append(len(result.planned.slots[3]['tracks']))
            if len(calls) == 1:
                # Simulate 3 leading songs colliding with already-visible heads of slots 0..2.
                tail = result.planned.slots[3]['tracks'][:3]
                result.planned.slots[3]['tracks'] = [*other_heads, *tail]
            elif len(calls) == 2:
                # Force the 4th song to share an artist with the 3rd song to confirm short-stream repair keeps it.
                third_artist = result.planned.slots[3]['tracks'][2]['artist']
                result.planned.slots[3]['tracks'][3] = {**result.planned.slots[3]['tracks'][3], 'artist': third_artist}
        return result

    monkeypatch.setattr(listening, 'prepare_direction', colliding_once)
    jobs = RadioDirectionJobs(work, listening, lambda current: current is s, lambda *_: None)
    orig_finish = jobs._finish

    def wrapped_finish(*args, **kwargs):
        res = orig_finish(*args, **kwargs)
        if not s.directions.pending:
            settled.set()
        return res

    monkeypatch.setattr(jobs, '_finish', wrapped_finish)
    try:
        jobs.request(s, force=True, slots=[3])
        assert settled.wait(5)
        assert len(calls) == 2
        assert len(s.directions.slots[3]['tracks']) == DEPTH
        heads = [branch['tracks'][0]['key'] for branch in s.directions.slots]
        assert len(heads) == len(set(heads)) == 4
    finally:
        jobs.cancel(s)
        work.coordinator.shutdown()
        assert work.coordinator.join(5)


def test_2459_empty_after_previous_head_trim_does_not_loop():
    s, listening = direction_session()
    prior = deepcopy(s.directions.slots[3])
    result = listening.prepare_direction(s, 3, force=True, cancelled=lambda: False)
    # Every song in the planned branch is already another stream's head -> stripped to 0 songs.
    result.planned.slots[3]['tracks'] = [deepcopy(s.directions.slots[0]['tracks'][0])]
    published = listening.publish_direction(s, result)
    assert published == ()
    assert s.directions.slots[3] == prior


def test_2459_unchanged_tail_after_previous_head_trim_does_not_loop():
    s, listening = direction_session()
    tail = deepcopy(s.directions.slots[3]['tracks'][:1])
    s.directions.slots[3]['tracks'] = deepcopy(tail)
    result = listening.prepare_direction(s, 3, force=False, cancelled=lambda: False)
    # Simulate a planner re-emitting slot 0's known head ahead of the exact same tail.
    result.planned.slots[3]['tracks'] = [deepcopy(s.directions.slots[0]['tracks'][0]), *deepcopy(tail)]
    published = listening.publish_direction(s, result)
    assert published == (3,)
    assert [track['key'] for track in s.directions.slots[3]['tracks']] == [track['key'] for track in tail]


def test_2459_replay_repair_excludes_other_stream_heads_at_index_zero_only():
    tracks = [dict(key=f'k{i}', video_id=f'v{i}', title=f'Song {i}', artist=f'Artist {i}') for i in range(3)]
    history = [tracks[1], tracks[2], tracks[0]]
    hard_calls = []

    def next_track(seq, *, excluded=(), hard_excluded=None, allow_relax=True, **_kwargs):
        if not allow_relax:
            return None
        hard = set(hard_excluded or ())
        hard_calls.append(frozenset(hard))
        blocked = hard | {history[-1]['key']}
        for track in history:
            if track['key'] not in blocked:
                return {**track, '_radio_replay': True}
        return None

    candidates = SimpleNamespace(next_track=next_track, direction_anchor=lambda *a, **kw: None,
        cluster_for=lambda _t: 'local', modes={}, tuning=dict(DEFAULTS),
        retain=lambda _tracks: None, rng=random.Random(3))
    menu = RadioDirections(candidates, tracks[0])
    menu.slots[0] = menu._proposal(tracks[1], [{**tracks[1], '_radio_replay': True}, {**tracks[2], '_radio_replay': True}])
    menu.slots[1] = menu._proposal(tracks[2], [{**tracks[2], '_radio_replay': True}])
    menu.slots[2] = menu._proposal(tracks[0], [])
    menu.slots[3] = menu._proposal(tracks[0], [])
    menu.update_slot(1, history, [], transition=3)
    assert [t['key'] for t in menu.slots[1]['tracks']] == ['k2', 'k1']
    # Index 0 excluded slot 0's head ('k1'), while index 1 allowed 'k1' in the tail.
    assert 'k1' in hard_calls[0]
    assert 'k1' not in hard_calls[1]


def test_2459_work_slots_requeues_short_alternative_stream():
    s, _listening = direction_session()
    s.directions.slots[2]['tracks'] = s.directions.slots[2]['tracks'][:3]
    slots = s.directions.work_slots(list(s.heard), s.transition)
    assert 2 in slots
