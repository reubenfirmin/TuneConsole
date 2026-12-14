"""Verify contention elimination (#2362), cooldown/clean-skip (#2360), and radio/repo speedups (#2361)."""
from copy import deepcopy
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from tests.conftest import seed_catalog_track
from yt_playlist.composition import choice_composition
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.core.evidence_inventory import Inventory
from yt_playlist.core.evidence_ledger import EvidenceLedger
from yt_playlist.core.worker_coordinator import Again
from yt_playlist.rec import choice_evidence, group_roots, rec_worker
from yt_playlist.rec.maintenance import Projections
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.repos import listening_views, recording_library
from yt_playlist.repos.music_api import MusicAPIRepo


def test_2362_evidence_scan_runs_outside_admission_while_response_proceeds(file_backed_store, monkeypatch):
    store = file_backed_store
    ledger = store.rec_ledger.evidence()
    ctx = ledger.artifact({'at': 1})
    ledger.put('opportunity', 'opp-1', {
        'schema': 1, 'id': 'opp-1', 'format': 'radio',
        'at': 1, 'observed_at': 1, 'episode_id': 'ep-1',
        'context': ctx, 'options': [{'id': 'opt-1'}],
    })

    # Verify composition wires group_roots.admission to ChoiceStorage and
    # maintain_storage no longer acquires group_roots.admission around _maintain_storage.
    assert choice_composition.storage(store).admission is not None

    scan_orig = Inventory.scan
    entered, release = Event(), Event()
    observed = {'held_admission_during_scan': None, 'response_result': None}

    def blocked_scan(self_inv, **kwargs):
        if not entered.is_set():
            try:
                with group_roots.admission(store, blocking=False):
                    observed['held_admission_during_scan'] = False
            except WorkBudgetExceeded:
                observed['held_admission_during_scan'] = True
            entered.set()
            assert release.wait(10)
        return scan_orig(self_inv, **kwargs)

    monkeypatch.setattr(Inventory, 'scan', blocked_scan)

    # Avoid sibling #2098 maintenance_phase CHECK failure while testing ChoiceStorage.run contention.
    monkeypatch.setattr(store.evidence_files, 'update_maintenance', lambda **kwargs: None)

    from concurrent.futures import ThreadPoolExecutor

    responses = choice_composition.responses(store)
    with ThreadPoolExecutor(max_workers=2) as pool:
        maint_future = pool.submit(choice_evidence.maintain_storage, store, 10**6)
        assert entered.wait(5)
        try:
            resp_future = pool.submit(
                responses.respond, 'opp-1', 'choice', 100.0,
                option_id='opt-1', action_id='act-1', synchronous=True,
            )
            observed['response_result'] = resp_future.result(5)
        finally:
            release.set()
        maint_result = maint_future.result(10)

    assert observed['held_admission_during_scan'] is False
    assert observed['response_result'] is True
    assert not maint_result.get('deferred')


def test_2362_should_yield_in_inventory_scan_defers_cleanly(store):
    ledger = store.rec_ledger.evidence()
    ctx = ledger.artifact({'at': 1})
    ledger.put('opportunity', 'opp-yield', {
        'schema': 1, 'id': 'opp-yield', 'format': 'radio',
        'at': 1, 'observed_at': 1, 'episode_id': 'ep-y',
        'context': ctx, 'options': [{'id': 'o1'}],
    })
    assert ledger.maintain(10**6, should_yield=lambda: True) == {'deferred': True}


def test_2360_clean_evidence_skip_cooldowns_and_idle_reconcile(store, monkeypatch):
    calls = []
    orig_maintain = choice_evidence._maintain_storage

    def counting_maintain(s, now, **kwargs):
        calls.append(now)
        return orig_maintain(s, now, **kwargs)

    monkeypatch.setattr(choice_evidence, '_maintain_storage', counting_maintain)
    store.rec_ledger.evidence()  # initialize file storage cleanly
    first = choice_evidence.maintain_storage(store, 100_000.0)
    assert not first.get('skipped')
    assert len(calls) == 1

    # Immediate repeat same day, <75% budget, unchanged generation skips without scanning.
    second = choice_evidence.maintain_storage(store, 100_060.0)
    assert second.get('skipped') is True
    assert len(calls) == 1

    # Next calendar day clears fast-skip.
    choice_evidence.maintain_storage(store, 200_000.0)
    assert len(calls) == 2

    # Projections cooldowns (300s for trends/eclecticism, immediate bypass on request).
    monkeypatch.setattr('yt_playlist.rec.maintenance.input_fingerprints', lambda s, kinds, now: {k: ('fp', False) for k in kinds})
    monkeypatch.setattr('yt_playlist.rec.maintenance.inputs', lambda s, kind, now: ('fp', False))
    monkeypatch.setattr('yt_playlist.rec.trend_rollups.build', lambda s, now: {'built': True})
    monkeypatch.setattr('yt_playlist.library.eclecticism.prepare', lambda s, now: {'built': True})
    scheduled = []
    proj = Projections(
        store, lambda: 100.0, Mock(),
        accepting=lambda: True,
        schedule=lambda p: scheduled.append(dict(p)) or True,
        execute=lambda label, fn, s, now: fn(s, now),
    )
    proj.run('trends')
    proj.run('eclecticism')
    assert proj.retry_at['trends'] > 0
    assert proj.retry_at['eclecticism'] > 0
    proj.poll(kinds=('trends', 'eclecticism'))
    assert scheduled == []
    proj.request('trends')
    assert scheduled == [{'trends': True}]

    # RecWorker._reconcile_history returns Again(300) when idle vs Again(60) when changed.
    fake_store = SimpleNamespace(
        history=SimpleNamespace(reconcile_spotify=lambda matcher: False),
        tracks=SimpleNamespace(recording_matcher=object()),
    )
    w = rec_worker.RecWorker.__new__(rec_worker.RecWorker)
    w.enabled = True
    w._stop = Event()
    w.work = SimpleNamespace(accepting=True)
    w.ctx = SimpleNamespace(store=fake_store)
    idle_step = w._reconcile_history()
    assert isinstance(idle_step, Again) and idle_step.after == 300
    fake_store.history.reconcile_spotify = lambda matcher: True
    active_step = w._reconcile_history()
    assert isinstance(active_step, Again) and active_step.after == 60


def test_2361_playlist_refresh_measured_scores_member_sources_and_details(file_backed_store, monkeypatch):
    store = file_backed_store
    e1 = seed_catalog_track(store, 'k1|a', 'Song 1', 'Artist 1', video_id='v1')
    e2 = seed_catalog_track(store, 'k2|a', 'Song 2', 'Artist 2', video_id='v2')
    e3 = seed_catalog_track(store, 'k3|a', 'Song 3', 'Artist 3', video_id='v3')
    rid1 = store.tracks.recording_for_source('v1')
    rid2 = store.tracks.recording_for_source('v2')
    rid3 = store.tracks.recording_for_source('v3')

    with store.conn:
        a1 = store.conn.execute("INSERT INTO albums(title,artist,metadata_rank) VALUES ('Alb 1','Artist 1',0) RETURNING id").fetchone()[0]
        a3 = store.conn.execute("INSERT INTO albums(title,artist,metadata_rank) VALUES ('Alb 3','Artist 3',0) RETURNING id").fetchone()[0]
        store.conn.execute("INSERT INTO album_provider_ids(provider,provider_id,album_id) VALUES ('youtube','alb-1',?)", (a1,))
        store.conn.execute("INSERT INTO album_provider_ids(provider,provider_id,album_id) VALUES ('youtube','alb-3',?)", (a3,))
        store.conn.execute(
            "INSERT INTO album_item_observations(album_id,entry_id,recording_id,provider) VALUES (?,?,?,'youtube')",
            (a1, e1, rid1),
        )
        store.conn.execute(
            "INSERT INTO album_item_observations(album_id,entry_id,recording_id,provider) VALUES (?,?,?,'youtube')",
            (a3, e3, rid3),
        )
        tl1 = store.conn.execute(
            "INSERT INTO album_tracklists(album_id,provider,provider_id,revision,capture_kind,status,order_status,expected_count) "
            "VALUES (?,'youtube','alb-1',1,'provider','complete','known',1) RETURNING id",
            (a1,),
        ).fetchone()[0]
        tl3 = store.conn.execute(
            "INSERT INTO album_tracklists(album_id,provider,provider_id,revision,capture_kind,status,order_status,expected_count) "
            "VALUES (?,'youtube','alb-3',1,'provider','complete','known',1) RETURNING id",
            (a3,),
        ).fetchone()[0]
        store.conn.execute("UPDATE albums SET current_tracklist_id=? WHERE id=?", (tl1, a1))
        store.conn.execute("UPDATE albums SET current_tracklist_id=? WHERE id=?", (tl3, a3))
        store.conn.execute(
            "INSERT INTO album_track_occurrences(tracklist_id,position,recording_id,resolution_status) VALUES (?,0,?,'resolved')",
            (tl1, rid1),
        )
        store.conn.execute(
            "INSERT INTO album_track_occurrences(tracklist_id,position,recording_id,resolution_status) VALUES (?,0,?,'resolved')",
            (tl3, rid3),
        )

    pid = store.playlists.repository.create_device_playlist(
        'Queue', [(e1, rid1, None), (e2, rid2, None)], now=10.0,
    )
    playlist = store.playlists.repository.device_playlist(pid)
    entries = playlist['entries']
    rev = playlist['content_hash']
    occ1, occ2 = entries[0]['id'], entries[1]['id']

    refreshes = []
    orig_refresh = recording_library.refresh

    def track_refresh(conn, recordings=(), **kwargs):
        refreshes.append(set(recordings))
        return orig_refresh(conn, recordings, **kwargs)

    monkeypatch.setattr(recording_library, 'refresh', track_refresh)

    # Reorder & source pin must NOT call recording_library.refresh at all.
    assert store.playlists.repository.edit_device_playlist(pid, rev, 'up', occurrence=occ2, now=20.0)
    rev = store.playlists.repository.device_playlist(pid)['content_hash']
    assert store.playlists.repository.edit_device_playlist(
        pid, rev, 'source', occurrence=occ1, source_policy='youtube', now=30.0,
    )
    assert refreshes == []

    # Append of a single track refreshes ONLY that track's recording.
    rev = store.playlists.repository.device_playlist(pid)['content_hash']
    assert store.playlists.repository.edit_device_playlist(
        pid, rev, 'append', added=[(e3, rid3, None)], now=40.0,
    )
    assert refreshes == [{rid3}]

    # MusicAPIRepo.member_sources returns full payload without joining catalog_tracks.
    music_api = MusicAPIRepo(store)
    members = music_api.member_sources('playlist', pid)
    assert [m['recording_id'] for m in members] == [rid2, rid1, rid3]
    assert all(m['sources'] and m['sources'][0]['video_id'] for m in members)

    # listening_views.materialized(needed=...) skips unused CTEs in recording_details.
    inputs, _ = listening_views.materialized(['k1|a'], needed=('eligible_listening_evidence', 'listening_day_counts'))
    assert 'recent_eligible_listening_evidence' in inputs
    assert 'recent_listening_day_counts' in inputs
    assert 'recent_listening_daily_snapshots' not in inputs
    assert 'recent_listening_activity' not in inputs
    details = store.radio_catalog.recording_details(['k1|a'])
    assert details['k1|a']['title'] == 'Song 1'

    # measured_scores uses epoch cache on reader and invalidates on write.
    digest = '0' * 64
    with store.conn:
        m1 = store.conn.execute(
            "INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest) "
            "VALUES (?,'energize',0.8,1.0,'audio_measurement',?) RETURNING id",
            (rid1, digest),
        ).fetchone()[0]
        store.conn.execute(
            "INSERT INTO recording_vibes(recording_id,vibe,score,support,source,measurement_id) "
            "VALUES (?,'energize',0.8,1.0,'audio_measurement',?)",
            (rid1, m1),
        )
    with store.read_view() as view:
        repo = type(store.vibe_predictions.repository)(view)
        assert [tuple(r) for r in repo.measured_scores(preset='energize')] == [('energize', 0.8)]
        assert repo.measured_scores(preset='relax') == []
        # Repeat read hits _epoch_cached without executing SQL again.
        executed = []
        view.conn.set_trace_callback(executed.append)
        try:
            assert [tuple(r) for r in repo.measured_scores(preset='energize')] == [('energize', 0.8)]
        finally:
            view.conn.set_trace_callback(None)
        assert not any('recording_vibes' in sql for sql in executed), executed
        # Mutate DB commit epoch cleanly via writer connection and verify invalidation.
        with store.conn:
            m2 = store.conn.execute(
                "INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest) "
                "VALUES (?,'relax',0.6,1.0,'audio_measurement',?) RETURNING id",
                (rid2, digest),
            ).fetchone()[0]
            store.conn.execute(
                "INSERT INTO recording_vibes(recording_id,vibe,score,support,source,measurement_id) "
                "VALUES (?,'relax',0.6,1.0,'audio_measurement',?)",
                (rid2, m2),
            )
    with store.read_view() as view2:
        repo2 = type(store.vibe_predictions.repository)(view2)
        assert [tuple(r) for r in repo2.measured_scores(preset='relax')] == [('relax', 0.6)]


def test_2361_radio_for_tuning_preserves_pools_and_continue_sequence_skips_version_sql():
    fake_prepared = SimpleNamespace(
        current_reader=object(),
        for_tuning=lambda c: SimpleNamespace(comfort=c, current_reader=object(), planning_fact=lambda k, fn: fn()),
    )
    rc = object.__new__(RadioCandidates)
    rc.prepared = fake_prepared
    rc.tuning = {'comfort': 0.5, 'theme': 0.5, 'energy': 0.5}
    rc.rng = __import__('random').Random(1)
    rc.by_key = {'k1': {'key': 'k1', 'video_id': 'v1'}}
    rc.by_video = {'v1': rc.by_key['k1']}
    rc.membership = {'k1': 'm1'}
    rc.neighbours = {'m1': []}
    rc.vectors, rc.vector_reads, rc.affinities = {}, set(), {}
    rc.tracks, rc.index = [rc.by_key['k1']], {'k1': 0}
    rc.loaded, rc.rotated = {'m1'}, {'m1'}
    rc.catalog_pools, rc.intensity_pools = {'x': [rc.by_key['k1']]}, {'y': [rc.by_key['k1']]}
    rc.lazy_modes, rc.cluster_members = {'m1'}, {'m1': ['k1']}
    rc.pools = {'m1': [dict(rc.by_key['k1'])]}
    rc.prior = {'m1': {'k1': 0.9}}
    rc._tuning_read, rc._scoped_axes = True, True
    rc.axes = {'Rock': ('Rock', 'rock')}

    # Same comfort preserves loaded/pools/prior/axes.
    same = rc.for_tuning({'comfort': 0.5, 'theme': 0.8, 'energy': 0.5})
    assert same.loaded == {'m1'}
    assert same.pools == {'m1': [rc.by_key['k1']]}
    assert same.pools['m1'][0] is not rc.pools['m1'][0]
    assert same.axes == {'Rock': ('Rock', 'rock')}

    # Changed comfort clears lazy pools.
    changed = rc.for_tuning({'comfort': 0.2, 'theme': 0.8, 'energy': 0.5})
    assert changed.loaded == set()
    assert changed.pools == {'m1': []}

    # RadioDirections.continue_sequence does zero version_exclusion_videos SQL calls
    # when picked tracks aren't in confirmed_memberships.
    policy = {'confirmed_memberships': {'other': ['g1']}, 'destination_recordings': [], 'membership_revision': '1'}
    exclusion_calls = []
    catalog = SimpleNamespace(
        version_policy=lambda: policy,
        version_exclusion_videos=lambda selected, vers: exclusion_calls.append(tuple(selected)) or set(),
    )
    planning_calls = [0]

    def planning_fact(key, load):
        planning_calls[0] += 1
        return load()

    fake_cand = SimpleNamespace(
        tuning={'energy': 0.5, 'theme': 0.5},
        axes={},
        read_store=SimpleNamespace(tracks=catalog),
        prepared=SimpleNamespace(current_reader=object(), planning_fact=planning_fact),
    )
    directions = RadioDirections(fake_cand, {'key': 'seed', 'video_id': 'vs'})
    picks = iter([{'key': f'k{i}', 'video_id': f'v{i}'} for i in range(6)])
    out = directions.continue_sequence(
        [{'key': 'seed', 'video_id': 'vs'}], [], {'key': 'seed', 'video_id': 'vs'}, set(),
        depth=4, picker=lambda *args: next(picks, None),
    )
    assert len(out) == 4
    assert planning_calls[0] == 1
    assert exclusion_calls == []
