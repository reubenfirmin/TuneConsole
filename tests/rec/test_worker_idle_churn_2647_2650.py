"""Regression tests for #2647, #2648, #2649, and #2650 background-worker idle churn."""
import logging
from types import SimpleNamespace

from yt_playlist.controllers.updates import UpdateChecks
from yt_playlist.controllers.worker_executions import WorkerExecutions
from yt_playlist.controllers.youtube.playback import PlaybackRequest, QueueDelivery, YouTubePlayback
from yt_playlist.core.activity import Activity, WorkClosing
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.recommendation_pools import RankingChange
from yt_playlist.core.work_diagnostics import CpuDiagnostics
from yt_playlist.core.worker_coordinator import Again, WorkerCoordinator
from yt_playlist.core.worker_ledger import WorkerLedger
from yt_playlist.enrich.enrich_worker import EnrichWorker
from yt_playlist.rec import album_choices, choice_evidence, home_prepared, maintenance, recording_ranking
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.rec.retention_maintenance import Retention
from yt_playlist.rec.worker_tasks import ServingTasks
from yt_playlist.repos import individual_rankings
from yt_playlist.web.background_jobs import BackgroundJobs, CLEAN_MIRROR_SCAN_INTERVAL_S


# ---------------------------------------------------------------------------
# #2647: Idle EnrichWorker churn & provisional execution ledger flushing
# ---------------------------------------------------------------------------


def test_enrich_worker_idle_exponential_backoff_and_reset(file_backed_store, monkeypatch):
    work = SimpleNamespace(
        accepting=True,
        coordinator=SimpleNamespace(writer=None, cancel=lambda *a: None),
        schedule=lambda *a, **kw: None,
        run_worker=lambda name, fn, *a, **kw: fn(*a),
    )
    ctx = SimpleNamespace(
        store=file_backed_store,
        work=work,
        now_fn=lambda: 1000.0,
        logger=logging.getLogger('test'),
    )
    worker = EnrichWorker(ctx)
    monkeypatch.setattr(worker, '_drain_once', lambda allow_network=True: 0)
    monkeypatch.setattr(worker, '_enabled', lambda: True)

    waits = [worker._turn() for _ in range(7)]
    assert waits == [Again(3), Again(6), Again(12), Again(24), Again(48), Again(60), Again(60)]

    worker._started = True
    worker.trigger()
    assert worker._idle_streak == 0
    assert worker._turn() == Again(3)

    worker._idle_streak = 4
    worker.prioritize(('rec-1',))
    assert worker._idle_streak == 0


def test_enrich_idle_controllers_skip_finalizer_when_nothing_due(store, monkeypatch):
    finalized = []
    monkeypatch.setattr(
        'yt_playlist.controllers.enrichment_state.finalize',
        lambda fn, *a, **kw: finalized.append(fn.__name__) or fn(*a, **kw),
    )
    monkeypatch.setattr(
        'yt_playlist.controllers.enrichment_queue.finalize',
        lambda fn, *a, **kw: finalized.append(fn.__name__) or fn(*a, **kw),
    )

    assert store.enrichment_state.expire_provider_alternatives(1000.0) == 0
    assert store.enrichment_state.reconcile_provider_configuration({}) is None
    assert store.enrichment_queue.finish_run() is None
    assert finalized == []


def test_provisional_execution_defers_midrun_observe_and_discards_empty_run(tmp_path):
    ticks = {'mono': 1.0}
    executions = WorkerExecutions(WorkerLedger(tmp_path / 'workers'), now=lambda: 100.0, monotonic=lambda: ticks['mono'])
    snapshots = []

    def empty_task():
        ticks['mono'] = 8.0
        executions.observe(force=False)
        snapshots.append(len(executions.ledger.records(timings=True)))
        snapshots.append(len(executions.timings()[1][-1]['jobs']))
        return 0

    assert executions.run('bundle_ranking', empty_task, skip_empty=True) == 0
    assert snapshots == [0, 1]
    assert executions.records() == []
    assert all(not row['jobs'] for row in executions.timings()[1])


# ---------------------------------------------------------------------------
# #2648: Comfort quantization, pool cutoff, and thread-safe epoch gating
# ---------------------------------------------------------------------------


def test_comfort_recency_is_quantized_to_whole_days(store, monkeypatch):
    eid = store.tracks.upsert_track('v-comfort', 'Comfort Song', 'Artist C', 'Album C', 180, True)
    rid = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (eid,)).fetchone()[0]
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (rid,)).fetchone()[0]
    monkeypatch.setattr(
        store.rec_candidates, 'comfort_facts',
        lambda keys: [{'key': k, 'liked': True, 'plays': 2, 'last_played': 100.0} for k in keys],
    )
    subjects = {rid: {'recording_id': rid, 'identity_key': key, 'in_library': True}}
    day35 = 100.0 + 35 * 86400
    early = recording_ranking._placements(store, subjects, None, day35 + 10.0, None)[('home', 'all', 'comfort')]
    late = recording_ranking._placements(store, subjects, None, day35 + 80000.0, None)[('home', 'all', 'comfort')]
    assert early and early == late


def test_vibe_pool_cutoff_and_unchanged_progress_skip_writes(store):
    rids = []
    with atomic_write(store):
        for idx in range(individual_rankings.VIBE_POOL_CAP + 1):
            tid = store.tracks.upsert_track(f'vid_{idx}', f'Song {idx}', 'Artist', 'Album', 180, True)
            rid = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (tid,)).fetchone()[0]
            rids.append(rid)
        changes = [RankingChange(rid, float(i + 1), 0.5) for i, rid in enumerate(rids[:-1])]
        individual_rankings.revise(store.conn, 'vibe:relax', '', 'wheelhouse', changes, 100.0, set(rids[:-1]))

    before_changes = store.conn.total_changes
    with atomic_write(store):
        individual_rankings.revise(
            store.conn, 'vibe:relax', '', 'wheelhouse',
            [RankingChange(rids[-1], float(individual_rankings.VIBE_POOL_CAP + 50), 0.1)],
            101.0, {rids[-1]},
        )
    # COMMIT alone triggers zero row writes inside revise when candidate is past cutoff.
    assert store.conn.total_changes == before_changes

    progress = ('done', None)
    store.recommendations.apply_ranking_batch({}, progress, 100.0, None)
    after_first = store.conn.total_changes
    store.recommendations.apply_ranking_batch({}, progress, 101.0, None)
    assert store.conn.total_changes == after_first


def test_rec_worker_rank_rechecks_scoped_inputs_without_an_idle_sweep(file_backed_store, monkeypatch):
    worker = RecWorker(SimpleNamespace(store=file_backed_store, now_fn=lambda: 1000.0, logger=logging.getLogger('test')))
    monkeypatch.setattr(recording_ranking, 'run_batch', lambda *a, **kw: False)
    monkeypatch.setattr(worker._group_rankings, 'run', lambda *a, **kw: False)
    monkeypatch.setattr(worker._vibe_readiness, 'run', lambda *a, **kw: False)

    assert worker._rank_recordings() == Again(60)
    captures = []
    capture = file_backed_store.capture_revisions
    monkeypatch.setattr(file_backed_store, 'capture_revisions', lambda deps: (
        captures.append(deps), capture(deps))[1])

    assert worker._rank_recordings() == Again(300)
    assert len(captures) == 1
    assert ('recording_vibes', '') in captures[0]


def test_rec_worker_day_rollover_single_batch_triggers_downstream_passes(file_backed_store, monkeypatch):
    from yt_playlist.core.worker_coordinator import finalize

    eid = file_backed_store.tracks.upsert_track('v-rollover', 'Rollover', 'Artist', 'Album', 180, True)
    rid = file_backed_store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (eid,)).fetchone()[0]
    clock = {'now': 1000.0}
    worker = RecWorker(SimpleNamespace(store=file_backed_store, now_fn=lambda: clock['now'], logger=logging.getLogger('test')))
    group_runs = []
    readiness_runs = []

    def fake_run_batch(store, now, **kw):
        # On day rollover, write a pool/candidate update via individual_rankings.revise and finish in 1 batch (False)
        if now > 2000.0:
            def write_pool():
                with atomic_write(file_backed_store):
                    individual_rankings.revise(
                        file_backed_store.conn, 'vibe:relax', '', 'comfort',
                        [RankingChange(rid, 1.0, 0.5)], now, {rid},
                    )
            finalize(write_pool)
        return False

    monkeypatch.setattr(file_backed_store.prepared_content, 'has_pending', lambda: False)
    monkeypatch.setattr(recording_ranking, 'run_batch', fake_run_batch)
    monkeypatch.setattr(worker._group_rankings, 'run', lambda *a, **kw: group_runs.append(clock['now']) or False)
    monkeypatch.setattr(worker._vibe_readiness, 'run', lambda *a, **kw: readiness_runs.append(clock['now']) or False)

    assert worker._rank_recordings() == Again(60)
    assert len(group_runs) == 1 and len(readiness_runs) == 1

    # Advance clock by 1 day; 1-batch run_batch writes pools and returns False
    clock['now'] += 86400.0
    assert worker._rank_recordings() == Again(60)
    assert len(group_runs) == 2
    assert len(readiness_runs) == 2
    assert worker._rank_recordings() == Again(300)


# ---------------------------------------------------------------------------
# #2649: Retention reader prechecks, contention backoff, and idle suppression
# ---------------------------------------------------------------------------


def test_retention_skips_idle_history_finalizer_and_suppresses_idle_execution(file_backed_store, tmp_path, monkeypatch):
    finalized = []
    monkeypatch.setattr('yt_playlist.controllers.retention.finalize',
                        lambda fn, *a, **kw: finalized.append(fn.__name__) or fn(*a, **kw))
    result = file_backed_store.retention.maintain_runtime_history(1000.0)
    assert all(v in (0, False) for v in result.values())
    assert finalized == []

    # A retained rating document should not keep scheduling cleanup.
    aid = file_backed_store.accounts.upsert_account('main', 'Main', is_master=True)
    file_backed_store.player_events.record_player_event(
        aid, 'rate', 'vid-keep', None, None, None, '{"httpStatus": 200}', 100.0,
    )
    file_backed_store.retention.maintain_runtime_history(1000.0)
    assert finalized == []
    assert file_backed_store.retention.managed.repository.has_prunable_history(1000.0) is False
    file_backed_store.settings.set_setting('unrelated_setting', '1')
    file_backed_store.retention.maintain_runtime_history(1000.0)
    assert finalized == []

    executions = WorkerExecutions(WorkerLedger(tmp_path / 'workers'), now=lambda: 100.0, monotonic=lambda: 1.0)
    retention = Retention(
        file_backed_store, lambda: 1000.0, logging.getLogger('test'),
        execute=lambda _job, fn, *a, progress=False, **kw: fn(*a, **kw),
        monotonic=lambda: 100.0,
        worker_run=executions.track,
    )
    monkeypatch.setattr(file_backed_store.retention, 'maintain_managed_files', lambda now: 0)
    monkeypatch.setattr(file_backed_store.retention, 'maintain_prediction_provenance', lambda now: 0)
    monkeypatch.setattr(file_backed_store.retention, 'collect_musical_profiles', lambda now: 0)
    monkeypatch.setattr(file_backed_store.retention, 'collect_embeddings', lambda now: 0)
    monkeypatch.setattr(file_backed_store.retention, 'maintain_runtime_history', lambda now: {})
    monkeypatch.setattr(file_backed_store.retention, 'maintain_undo_history', lambda now: {'pending': False})
    monkeypatch.setattr(file_backed_store.retention, 'reclaim_database_pages', lambda: {'reclaimed': 0, 'pending': False})
    monkeypatch.setattr('yt_playlist.rec.group_roots.maintain_retention', lambda store: {'pending': False})
    monkeypatch.setattr('yt_playlist.rec.measurement.maintain_storage', lambda store, now: {'pending': False})
    monkeypatch.setattr('yt_playlist.rec.vibe_accuracy.prepare',
                        lambda store, prev, **kw: SimpleNamespace(pending=False, ready=True))

    retention.run()
    assert executions.records() == []


def test_retention_worker_rechecks_event_ownership_without_using_the_writer(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('main', 'Main', is_master=True)
    event = store.player_events.record_player_event(
        account, 'rate', 'retained', None, None, None, '{"httpStatus": 200}', 100.0)
    repo = store.retention.managed.repository
    assert repo.maintain_history(1000.0)['playback_events'] == 0
    coordinator = WorkerCoordinator(writer=store)
    try:
        def due():
            return repo.has_prunable_history(1000.0)

        assert not coordinator.submit(due, key='check retained rating').result(5)
        with store.conn:
            store.conn.execute('DELETE FROM player_events WHERE id=?', (event,))
        assert coordinator.submit(due, key='check orphaned rating').result(5)
        assert store.retention.maintain_runtime_history(1000.0)['playback_events'] == 1
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)


def test_orphans_contention_backs_off_to_idle_window(file_backed_store, monkeypatch):
    retention = Retention(
        file_backed_store, lambda: 1000.0, logging.getLogger('test'),
        execute=lambda _job, fn, *a, progress=False, **kw: fn(*a, **kw),
        monotonic=lambda: 500.0,
    )
    monkeypatch.setattr(file_backed_store.retention, 'maintain_managed_files', lambda now: 0)
    file_backed_store.retention.managed.contention_deferred = True
    monkeypatch.setattr(file_backed_store.retention, 'managed_pending', lambda: True)
    monkeypatch.setattr(file_backed_store.retention, 'maintain_prediction_provenance', lambda now: 0)
    monkeypatch.setattr(file_backed_store.retention, 'collect_musical_profiles', lambda now: 0)
    monkeypatch.setattr(file_backed_store.retention, 'collect_embeddings', lambda now: 0)
    monkeypatch.setattr(file_backed_store.retention, 'maintain_runtime_history', lambda now: {})
    monkeypatch.setattr(file_backed_store.retention, 'maintain_undo_history', lambda now: {'pending': False})
    monkeypatch.setattr(file_backed_store.retention, 'reclaim_database_pages', lambda: {'reclaimed': 0, 'pending': False})
    monkeypatch.setattr('yt_playlist.rec.group_roots.maintain_retention', lambda store: {'pending': False})
    monkeypatch.setattr('yt_playlist.rec.measurement.maintain_storage', lambda store, now: {'pending': False})
    monkeypatch.setattr('yt_playlist.rec.vibe_accuracy.prepare',
                        lambda store, prev, **kw: SimpleNamespace(pending=False, ready=True))

    next_at = retention.run()
    assert next_at >= 530.0


# ---------------------------------------------------------------------------
# #2650: Radio sync, BackgroundJobs, Updates, Grooming memo hits, LocalMusic, CPU
# ---------------------------------------------------------------------------


def test_youtube_playback_sync_skips_unchanged_mirror_and_radio_idle_not_recorded(store, tmp_path):
    request_calls = []
    dispatched = []
    req = PlaybackRequest('PL-1', ('v1', 'v2'), refresh=True)
    mirror = {'provider_playlist_id': 'PL-1', 'local_revision': 'rev-1', 'account_id': 1}
    youtube = SimpleNamespace(
        _store=store,
        mirror_state=lambda pid: mirror,
        publish_membership=lambda pid, clients: ('PL-1', 'rev-1'),
    )
    bridge = SimpleNamespace(
        playback_intent_current=lambda intent: True,
        send_control=lambda payload, intent=None: dispatched.append(payload) or True,
    )
    playback = YouTubePlayback(
        bridge,
        youtube=youtube,
        clients=lambda: {},
        request=lambda pid, **kw: request_calls.append(pid) or req,
        work=SimpleNamespace(accepting=True),
    )
    delivery = QueueDelivery(1, 10, ('v1', 'tok-1'), lambda: True, membership=('PL-1', 'rev-1'))

    assert playback.sync(delivery) is True
    assert len(request_calls) == 1
    assert len(dispatched) == 1

    # Recheck the local queue, but do not resend an identical request.
    store.settings.set_setting('unrelated_setting', '1')
    assert playback.sync(delivery) is False
    assert len(dispatched) == 1

    # Another video ID for the same recording can appear without a playlist edit.
    req = PlaybackRequest('PL-1', ('v1', 'v2'), refresh=True, video_id_groups=(('v1', 'alt'), ('v2',)))
    assert playback.sync(delivery) is True
    assert len(dispatched) == 2
    assert dispatched[-1]['videoIdGroups'] == [['v1', 'alt'], ['v2']]

    # Idle radio monitor tick does not append a worker_ledger row.
    executions = WorkerExecutions(WorkerLedger(tmp_path / 'radio_workers'), now=lambda: 100.0, monotonic=lambda: 1.0)
    session = SimpleNamespace(directions=SimpleNamespace(slots=(None,), active=0), stop=SimpleNamespace(is_set=lambda: False))
    fake_radio = SimpleNamespace(
        ctx=SimpleNamespace(store=store),
        playback=SimpleNamespace(sync=lambda d: False),
        persistence=SimpleNamespace(save_if_dirty=lambda s: False),
        _delivery=lambda s: None,
        _observe_recording_progress=lambda s: False,
        _maintain_recordings=lambda s: False,
        _refresh_now=lambda s: False,
    )
    with executions.track('radio_session') as execution:
        progressed = bool(fake_radio._observe_recording_progress(session))
        synced = bool(fake_radio.playback.sync(None))
        maintained = bool(fake_radio._maintain_recordings(session))
        refreshed = bool(fake_radio._refresh_now(session))
        saved = bool(fake_radio.persistence.save_if_dirty(session))
        if execution is not None and not (progressed or synced or maintained or refreshed or saved):
            execution.record = False
    assert executions.records() == []


def test_background_jobs_clean_mirror_cadence_and_single_read_update_tick(tmp_path):
    assert CLEAN_MIRROR_SCAN_INTERVAL_S == 21600.0

    reads = []

    class State:
        def __init__(self):
            self.value = (None, None, None)

        def release_check(self):
            reads.append(True)
            return self.value

        def schedule_release_check(self, deadline):
            self.value = (None, deadline, None)

        def record_release_check(self, now, latest):
            self.value = (now, None, latest)

    checks = UpdateChecks(State(), SimpleNamespace(get_setting=lambda k: None), lambda: '1.0',
                          current_version=lambda: '1.0', install_kind=lambda: 'release')
    checks.tick(100.0)
    assert len(reads) == 1
    checks.tick(200.0)
    assert len(reads) == 2

    executions = WorkerExecutions(WorkerLedger(tmp_path / 'mirror_workers'), now=lambda: 100.0, monotonic=lambda: 1.0)
    mirror_store = SimpleNamespace(youtube=SimpleNamespace(
        mirror_batch=lambda cursor, limit, dirty_only=False: [] if dirty_only else ([1] if cursor == 0 else []),
        reconcile_mirror=lambda pid, clients, defer_uncertain=True: 'confirmed',
    ))
    activity = Activity()
    activity.run_worker = lambda name, fn: executions.run(name, fn)
    activity.schedule = lambda *a, **kw: None
    ctx = SimpleNamespace(
        store=mirror_store,
        clients=lambda: {},
        now_fn=lambda: 100.0,
        logger=logging.getLogger('test'),
        work=activity,
    )
    jobs = BackgroundJobs(ctx)
    jobs._mirror()
    assert executions.records() == []


def test_memoized_home_grooming_skips_redundant_writes_and_evidence_suppresses_skip(store, tmp_path, monkeypatch):
    from yt_playlist.rec import discover

    monkeypatch.setattr(discover, 'pick_discovered_albums', lambda *a, **kw: [])
    monkeypatch.setattr(discover, 'pick_discovered_artists', lambda *a, **kw: [])
    monkeypatch.setattr(album_choices, 'prepare', lambda *a, **kw: [])
    monkeypatch.setattr('yt_playlist.rec.fresh_pool.pick', lambda *a, **kw: [])
    monkeypatch.setattr('yt_playlist.rec.choice_evidence.model_context', lambda *a, **kw: {'g': 1})

    monkeypatch.setattr('yt_playlist.rec.surfaces.rediscover_playlists', lambda *a, **kw: [])
    monkeypatch.setattr('yt_playlist.rec.surfaces.rediscover_albums', lambda *a, **kw: [])
    monkeypatch.setattr('yt_playlist.rec.surfaces.rediscover_tracks', lambda *a, **kw: [])

    album_choices.prepare_cached(store, 1000.0)
    home_prepared.prepare_discovery(store, 1000.0)
    assert home_prepared.prepare_revisit(store, 1000.0)

    writes = []
    orig_prepare_home = store.rec_proposals.prepare_home

    def tracked_prepare_home(*a, **kw):
        writes.append(kw.get('surface'))
        return orig_prepare_home(*a, **kw)

    monkeypatch.setattr(store.rec_proposals, 'prepare_home', tracked_prepare_home)
    assert album_choices.prepare_cached(store, 1001.0) is not None
    assert home_prepared.prepare_discovery(store, 1001.0) is not None
    assert home_prepared.prepare_revisit(store, 1001.0)
    assert writes == []

    # ServingTasks.evidence suppresses execution ledger on {'skipped': True}
    executions = WorkerExecutions(WorkerLedger(tmp_path / 'ev_workers'), now=lambda: 100.0, monotonic=lambda: 1.0)
    tasks = ServingTasks(SimpleNamespace(store=store, now_fn=lambda: 1000.0),
                         lambda _name, fn, *a, **kw: fn(*a, **kw))
    monkeypatch.setattr(choice_evidence, 'maintain_storage',
                        lambda *a, **kw: {'skipped': True, 'deferred': False})
    executions.run('evidence_storage', lambda: tasks.evidence(should_yield=lambda: False))
    assert executions.records() == []


def test_projections_schedule_only_changed_inputs_and_catalog_groom_backs_off(file_backed_store, monkeypatch):
    scheduled = []
    fake_fps = {}
    monkeypatch.setattr(maintenance, 'input_fingerprints', lambda store, kinds, now: {
        k: fake_fps.setdefault(k, ({}, 0, None, True)) for k in kinds})

    projections = maintenance.Projections(
        file_backed_store,
        lambda: 1000.0,
        logging.getLogger('test'),
        accepting=lambda: True,
        schedule=lambda pending: scheduled.append(pending) or True,
        execute=lambda *a: None,
    )
    projections.poll()
    projections.completed.update(fake_fps)
    projections.active.clear()
    scheduled.clear()

    projections.poll()
    file_backed_store.settings.set_setting('proj-wake', '1')
    projections.poll()
    assert not scheduled
    fake_fps['cleanup'] = ({'playlists': 1}, 0, None, True)
    projections.poll()
    assert scheduled == [{'cleanup': True}]

    # Catalog groom backs off 60s when nothing is due.
    worker = RecWorker(SimpleNamespace(store=file_backed_store, now_fn=lambda: 1000.0, logger=logging.getLogger('test')))
    monkeypatch.setattr(file_backed_store.tracks, 'catalog_groom_due', lambda now: False)
    ticks = {'now': 100.0}
    monkeypatch.setattr('yt_playlist.rec.rec_worker.time.monotonic', lambda: ticks['now'])
    worker._catalog_groom_check = 0.0
    worker._poll_catalog_groom()
    assert worker._catalog_groom_check == 160.0


def test_local_music_dir_mtime_cache_skips_walk_and_cpu_diagnostics_skips_proc(store, tmp_path, monkeypatch):
    from yt_playlist.library import local_music, local_scan
    from yt_playlist.library.local_music import LocalMusic

    music_dir = tmp_path / 'music'
    music_dir.mkdir()
    (music_dir / 'song.mp3').write_bytes(b'audio')

    music = LocalMusic(store, SimpleNamespace(accepting=False), lambda: False)
    music._publish({
        'folders': {str(music_dir): {'available': True}},
        'files': {'m1': {'root': str(music_dir), 'file': 'song.mp3',
                         'revision': list(local_music.file_revision((music_dir / 'song.mp3').lstat()))}},
    })
    walks = []
    orig_audio_files = local_scan.audio_files
    monkeypatch.setattr(local_scan, 'audio_files', lambda root: (walks.append(root), orig_audio_files(root))[1])

    music.check_folders()
    music.check_folders()
    music.check_folders()
    assert len(walks) == 1

    # Adding a new file changes directory st_mtime_ns and wakes the walk immediately.
    queued = []
    monkeypatch.setattr(music, '_queue_auto_scan', lambda root: queued.append(root))
    (music_dir / 'added.mp3').write_bytes(b'added')
    music.check_folders()
    assert len(walks) == 2
    assert queued == [str(music_dir)]

    # CpuDiagnostics skips _native_cpu() when idle.
    diag = CpuDiagnostics(SimpleNamespace(active=()))
    native_calls = []
    monkeypatch.setattr(diag, '_native_cpu', lambda: native_calls.append(True) or {})
    waits = [False, True]
    monkeypatch.setattr(diag._stop, 'wait', lambda timeout: waits.pop(0))
    clocks = iter([10.0, 20.0])
    cpus = iter([1.0, 1.01])  # 0.1% CPU
    monkeypatch.setattr('yt_playlist.core.work_diagnostics.time.monotonic', lambda: next(clocks))
    monkeypatch.setattr('yt_playlist.core.work_diagnostics.time.process_time', lambda: next(cpus))
    diag._run()
    assert native_calls == []
