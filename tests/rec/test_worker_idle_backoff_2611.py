"""Verify #2611 idle worker backoff, epoch gating, and incomplete Home/TV retry deferral."""
import logging
from types import SimpleNamespace
from unittest.mock import Mock

from tests.test_mode_refresh_worker import scheduled
from yt_playlist.core.worker_coordinator import Again
from yt_playlist.rec import rec_worker, recording_ranking
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.rec.worker_dispatch import PendingDispatch
from yt_playlist.rec.worker_queue import Job


def test_rank_recordings_gates_repeated_idle_cycles_by_db_epoch(file_backed_store, monkeypatch):
    store = file_backed_store
    worker = RecWorker(SimpleNamespace(store=store, now_fn=lambda: 1000.0, logger=logging.getLogger('test')))
    group_calls = []
    readiness_calls = []
    monkeypatch.setattr(recording_ranking, 'run_batch', lambda *a, **kw: False)
    monkeypatch.setattr(worker._group_rankings, 'run', lambda *a, **kw: group_calls.append(True) or False)
    monkeypatch.setattr(worker._vibe_readiness, 'run', lambda *a, **kw: readiness_calls.append(True) or False)

    # First caught-up tick runs the idle cycle once and returns 60s.
    assert worker._rank_recordings() == Again(60)
    assert len(group_calls) == 1
    assert len(readiness_calls) == 1

    # Consecutive idle ticks with an unchanged DB epoch skip repeating the cycle and back off to 300s.
    assert worker._rank_recordings() == Again(300)
    assert worker._rank_recordings() == Again(300)
    assert len(group_calls) == 1
    assert len(readiness_calls) == 1

    # Unrelated writes do not wake idle ranking passes.
    store.settings.set_setting('worker-wake-test', '1')
    assert worker._rank_recordings() == Again(300)
    assert len(group_calls) == 1
    assert len(readiness_calls) == 1

    # Scoped writes wake only the matching pass.
    store.settings.set_setting('rec_param:ppr_alpha', '0.2')
    assert worker._rank_recordings() == Again(60)
    assert len(group_calls) == 2
    assert len(readiness_calls) == 1
    assert worker._rank_recordings() == Again(300)
    assert len(group_calls) == 2

    store.settings.set_setting('rec_param:breadth_bias', '0.15')
    assert worker._rank_recordings() == Again(60)
    assert len(group_calls) == 2
    assert len(readiness_calls) == 2


def test_rank_recordings_respects_prepare_retry_deadline(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(rec_worker.time, 'monotonic', lambda: clock[0])
    store = SimpleNamespace(
        db_epoch=lambda: (1, 0),
        settings=SimpleNamespace(get_setting=lambda _k: None),
        prepared_content=SimpleNamespace(has_pending=lambda: True),
        evidence_files=SimpleNamespace(maintenance_state=lambda: {'pending': False}),
    )
    worker = RecWorker(SimpleNamespace(store=store, now_fn=lambda: 1000.0, logger=logging.getLogger('test')),
                       enabled=False)
    scheduled_jobs = []
    monkeypatch.setattr(worker, '_accepting', lambda: True)
    monkeypatch.setattr(worker, '_schedule', lambda **kw: scheduled_jobs.append(kw))
    monkeypatch.setattr(recording_ranking, 'run_batch', lambda *a, **kw: False)
    monkeypatch.setattr(worker._group_rankings, 'run', lambda *a, **kw: False)
    monkeypatch.setattr(worker._vibe_readiness, 'run', lambda *a, **kw: False)

    worker.jobs.retry[Job.PREPARE].retry_at = 135.0
    assert worker._rank_recordings() == Again(35.0)
    assert not scheduled_jobs

    clock[0] = 135.0
    assert worker._rank_recordings() == Again(5)
    assert scheduled_jobs == [{'full': False, 'prepare': True}]


def test_incomplete_home_and_tv_jobs_back_off_without_spinning(scheduled, monkeypatch):
    worker, _targets = scheduled
    clock = [1000.0]
    home_calls = []
    tv_calls = []
    commands = SimpleNamespace(
        home=lambda: (home_calls.append(clock[0]), True)[1],
        poll_tv=lambda: None,
        tv=lambda: (tv_calls.append(clock[0]), (True, True))[1],
    )
    dispatch = PendingDispatch(
        worker.jobs.retry, commands, lock=worker._lock,
        checkpoint=Mock(), schedule=Mock(), clock=lambda: clock[0], logger=logging.getLogger('test'),
    )

    # Home returning dirty backs off 60s -> 120s -> 240s -> 300s and skips calls while gated.
    expected_home_waits = [60.0, 120.0, 240.0, 300.0]
    for step, wait in enumerate(expected_home_waits, start=1):
        list(dispatch.steps({Job.HOME: True}))
        assert len(home_calls) == step
        assert worker.jobs.retry[Job.HOME].dirty
        assert worker.jobs.retry[Job.HOME].retry_at == clock[0] + wait
        clock[0] += wait - 1.0
        list(dispatch.steps({Job.HOME: True}))
        assert len(home_calls) == step
        clock[0] += 1.0

    # TV returning (more=True, needs_fill=True): 5s fast fill first, then 120s -> 240s -> 300s backoff.
    expected_tv_waits = [5.0, 120.0, 240.0, 300.0]
    for step, wait in enumerate(expected_tv_waits, start=1):
        list(dispatch.steps({Job.TV: True}))
        assert len(tv_calls) == step
        assert worker.jobs.retry[Job.TV].dirty
        assert worker.jobs.retry[Job.TV].retry_at == clock[0] + wait
        clock[0] += wait


def test_rank_recordings_decouples_group_and_readiness_cycles(file_backed_store, monkeypatch):
    store = file_backed_store
    worker = RecWorker(SimpleNamespace(store=store, now_fn=lambda: 1000.0, logger=logging.getLogger('test')))
    monkeypatch.setattr(recording_ranking, 'run_batch', lambda *a, **kw: False)
    group_turns = [0]
    readiness_turns = [0]

    def run_groups(_store, _now):
        group_turns[0] += 1
        worker._group_rankings.remaining = [] if group_turns[0] >= 3 else ['g2']
        return bool(worker._group_rankings.remaining)

    def run_readiness(_store, _now):
        readiness_turns[0] += 1
        worker._vibe_readiness.pools = {} if readiness_turns[0] >= 2 else {'cruise': {}}
        return None

    monkeypatch.setattr(worker._group_rankings, 'run', run_groups)
    monkeypatch.setattr(worker._vibe_readiness, 'run', run_readiness)

    assert worker._rank_recordings() == Again(2)
    assert worker._rank_recordings() == Again(2)
    # Readiness finished on turn 2; only GroupPass remains on turn 3 -> returns 60s on completion.
    assert worker._rank_recordings() == Again(60)
    assert group_turns[0] == 3
    assert readiness_turns[0] == 2
    assert worker._rank_recordings() == Again(300)
    assert group_turns[0] == 3
    assert readiness_turns[0] == 2


def test_prepare_bundles_schedules_home_and_groups_only_when_not_deferred(scheduled, monkeypatch):
    from yt_playlist.composition import pool_composition
    worker, _targets = scheduled
    scheduled_jobs = []
    monkeypatch.setattr(worker, '_schedule', lambda **kw: scheduled_jobs.append(kw))
    monkeypatch.setattr(pool_composition, 'scheduled', lambda *a, **kw: False)

    assert worker._prepare_bundles(None) is False
    assert any(call.get('home') for call in scheduled_jobs)
    assert any(call.get('groups') for call in scheduled_jobs)

    scheduled_jobs.clear()
    monkeypatch.setattr(pool_composition, 'scheduled', lambda *a, **kw: None)
    assert worker._prepare_bundles(None) is None
    assert not any(call.get('home') or call.get('groups') for call in scheduled_jobs)


def test_taste_dispatch_respects_cooldown_gate(scheduled):
    worker, _targets = scheduled
    clock = [100.0]
    calls = []
    commands = SimpleNamespace(taste=lambda: calls.append(clock[0]) or False)
    dispatch = PendingDispatch(
        worker.jobs.retry, commands, lock=worker._lock,
        checkpoint=Mock(), schedule=Mock(), clock=lambda: clock[0], logger=logging.getLogger('test'),
    )

    dispatch.taste({Job.TASTE: True})
    assert len(calls) == 1
    assert not worker.jobs.retry[Job.TASTE].dirty

    clock[0] = 110.0
    dispatch.taste({Job.TASTE: True})
    assert len(calls) == 1
    assert worker.jobs.retry[Job.TASTE].dirty

    clock[0] = 130.0
    dispatch.taste({Job.TASTE: True})
    assert len(calls) == 2


def test_revise_and_replace_group_are_idempotent(store):
    from yt_playlist.core.recommendation_pools import RankingChange
    from yt_playlist.repos import individual_rankings

    tid = store.tracks.upsert_track('vid1', 'Track One', 'Artist One', 'Album One', 180, True)
    rid = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (tid,)).fetchone()[0]
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (rid,)).fetchone()[0]
    with store.conn.atomic():
        store.conn.execute("INSERT INTO taste_groups(external_key,created_at,name,display) VALUES ('grp1',100.0,'Group 1',1)")
        individual_rankings.revise(
            store.conn, 'home', 'all', 'wheelhouse', [RankingChange(rid, 1.0, 0.8)], 100.0, {rid},
        )
        individual_rankings.revise(
            store.conn, 'home', 'all', 'wheelhouse', [RankingChange(rid, 1.0, 0.8)], 200.0, {rid},
        )
        evaluated = store.conn.execute(
            'SELECT evaluated_at FROM recommendation_candidates WHERE recording_id=?', (rid,),
        ).fetchone()[0]
        assert evaluated == 100.0

        individual_rankings.replace_group(store.conn, 'grp1', [key], 100.0)
        individual_rankings.replace_group(store.conn, 'grp1', [key], 200.0)
        group_eval = store.conn.execute(
            "SELECT c.evaluated_at FROM recommendation_candidates c "
            "JOIN recommendation_pools p ON p.id=c.pool_id "
            "WHERE p.surface='radio' AND p.mode_key='grp1' AND p.pool_key='ppr'",
        ).fetchone()[0]
        assert group_eval == 100.0


def test_tv_full_pool_sets_ready_and_daily_expiry(monkeypatch):
    from yt_playlist.rec import tv
    seeds = [{'key': f'k{i}', 'title': f'Title {i}', 'artist': 'Artist', 'group': 'liked'} for i in range(3)]
    full_items = [{
        'video_id': f'vid_{i:06d}', 'title': f'T{i}', 'artist': 'Artist', 'kind': 'Music Video',
        'source_key': 'k0', 'source_artist': 'Artist', 'group': 'liked', 'duration': 200,
    } for i in range(tv.MAX_POOL)]
    published = []
    reader = SimpleNamespace(
        rec_query=SimpleNamespace(tracks_by_keys=lambda keys: {'k0': {}}),
        discovery=SimpleNamespace(discovered_tracks_by_keys=lambda keys, available_only=True: {}),
    )
    monkeypatch.setattr(tv, 'seed_tracks', lambda *a: seeds)
    monkeypatch.setattr(tv, 'eligible', lambda _r, items, _m, _now: list(items))
    previous = {'schema': tv.SCHEMA, 'key': 'k', 'at': 500, 'items': full_items,
                'attempted': [], 'offset': 0, 'state': 'searching', 'retry_at': 0}

    def publish(payload, **_kw):
        published.append(payload)
        return True

    more = tv._search_pool(reader, SimpleNamespace(search=lambda *a, **kw: []), 1000, previous, publish, False,
                           lambda item: {'verdict': 'video'})
    assert more is False
    assert published[-1]['state'] == 'ready'
    assert published[-1]['retry_at'] == 500 + tv.MAX_AGE


def test_playlist_mirror_skips_cooling_non_progressing_and_preserves_dirty_cursor(monkeypatch):
    from yt_playlist.web.background_jobs import BackgroundJobs, MIRROR_RETRY_COOLDOWN_S

    clock = [1000.0]
    monkeypatch.setattr('yt_playlist.web.background_jobs.time.monotonic', lambda: clock[0])
    reconciled = []
    outcomes = {1: 'conflict', 2: 'confirmed', 3: 'confirmed'}

    def mirror_batch(after, limit, *, dirty_only=False):
        if dirty_only:
            ids = [pid for pid in (1, 2) if pid > after]
        else:
            ids = [pid for pid in (1, 2, 3) if pid > after]
        return ids[:limit]

    ctx = SimpleNamespace(
        store=SimpleNamespace(youtube=SimpleNamespace(
            mirror_batch=mirror_batch,
            reconcile_mirror=lambda pid, _c, defer_uncertain=True: (reconciled.append(pid), outcomes[pid])[1],
        )),
        clients=lambda: {},
        now_fn=lambda: clock[0],
        work=SimpleNamespace(
            schedule=lambda *a, **kw: None,
            run_worker=lambda _name, fn: fn(),
            accepting=True,
            coordinator=SimpleNamespace(writer=object()),
        ),
    )
    jobs = BackgroundJobs(ctx)

    # First dirty turn hits playlist 1 -> conflict -> enters cooldown and advances cursor.
    assert jobs._mirror() == Again(0)
    assert reconciled == [1]
    assert jobs._dirty_mirror_cursor == 1

    # Second dirty turn processes playlist 2 -> confirmed.
    assert jobs._mirror() == Again(0)
    assert reconciled == [1, 2]
    assert jobs._dirty_mirror_cursor == 2

    # Clean scan sees playlist 1 is still cooling, skips it without resetting dirty cursor early.
    assert jobs._mirror() == Again(1)
    assert reconciled == [1, 2, 2]
    assert jobs._dirty_mirror_cursor == 2

    # Finish clean scan -> returns to idle and resets dirty cursor for next cycle.
    assert jobs._mirror() == Again(1)
    assert jobs._mirror() is None
    assert jobs._dirty_mirror_cursor == 0
    assert 1 in jobs._mirror_retry_at and jobs._mirror_retry_at[1] == clock[0] + MIRROR_RETRY_COOLDOWN_S


def test_rank_recordings_runs_scoped_revisions_inside_real_worker_coordinator_2630(file_backed_store, monkeypatch):
    from yt_playlist.core.activity import Activity
    from yt_playlist.core.worker_coordinator import WorkerCoordinator

    store = file_backed_store
    activity = Activity()
    activity.coordinator.shutdown()
    assert activity.coordinator.join(5)
    activity.coordinator = WorkerCoordinator(writer=store)
    ctx = SimpleNamespace(store=store, now_fn=lambda: 1000.0, logger=logging.getLogger('test'), work=activity)
    worker = RecWorker(ctx, enabled=False)
    monkeypatch.setattr(worker, '_accepting', lambda: True)
    monkeypatch.setattr(recording_ranking, 'run_batch', lambda *a, **kw: False)
    monkeypatch.setattr(worker._group_rankings, 'run', lambda *a, **kw: False)
    monkeypatch.setattr(worker._vibe_readiness, 'run', lambda *a, **kw: False)

    try:
        first = activity.coordinator.submit(worker._rank_recordings, key='rec: recording rankings')
        assert first.result(5) == Again(60)
        second = activity.coordinator.submit(worker._rank_recordings, key='rec: recording rankings')
        assert second.result(5) == Again(300)
    finally:
        activity.coordinator.shutdown()
        assert activity.coordinator.join(5)
