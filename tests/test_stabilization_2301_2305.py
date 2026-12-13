"""Focused regression tests for stabilization tickets #2301, #2302, #2303, #2304, and #2305."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from yt_playlist.core import fao, file_collection
from yt_playlist.core.activity import Activity, WorkBudgetExceeded, check_cancellable_work, work_budget
from yt_playlist.core.db_context import RequestRead, has_active_request_read
from yt_playlist.core.worker_coordinator import Again, WorkerCoordinator, finalizer
from yt_playlist.library import local_identification
from yt_playlist.rec import group_viz, home_prepared, live_group_worker
from yt_playlist.repos import (
    catalog_artist_evidence, group_neighbor_inputs, live_group_queries,
    recording_neighbor_edges, vibe_model_queries,
)
from yt_playlist.web.app import create_app


# --- #2301 ---

def test_early_adopter_notice_dismiss_writes_through_command_queue(file_backed_store):
    store = file_backed_store
    store.settings.set_setting('early_adopter_notice', 'pending')
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        response = client.post('/early-adopter-notice/dismiss')
        assert response.status_code == 204
    assert store.settings.get_setting('early_adopter_notice') == ''


def test_release_reader_rejects_locked_reader_pooling(file_backed_store):
    store = file_backed_store
    reader = store._acquire_reader(cached_statements=128)
    try:
        with reader._connection_lock:
            with pytest.raises(RuntimeError, match='connection lock'):
                store._release_reader(reader)
        assert reader not in store._reader_pool
    finally:
        reader.conn.close()


def test_recommendation_impressions_maintain_does_not_deadlock_in_worker(file_backed_store):
    store = file_backed_store
    coordinator = WorkerCoordinator(writer=store)
    try:
        store.rec_ledger.record_served_impressions(
            'req-1', 'home',
            [{'identity_key': 'song|artist', 'lane': 'wheelhouse', 'rank': 0, 'score': 1.0,
              'provenance': {'policy_kind': 'live'}}],
            now=100.0,
        )
        # Running maintain inside a background coordinator turn must not leak
        # a locked reader or call @finalizer under collector LOCK_EX.
        coordinator.submit(lambda: store.rec_ledger.maintain_impressions(100.0 + 30 * 86400)).result(5)
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)


def test_custom_commands_does_not_borrow_store_writer_lock(file_backed_store):
    store = file_backed_store
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        assert app.state.ctx.custom_commands.lock is not store._connection_lock


def test_collection_retention_active_does_not_lock_writer(file_backed_store):
    store = file_backed_store
    with store._connection_lock:
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(store.retention.collections.repository.active).result(2) is True


def test_corrupt_fao_checkpoint_and_aged_file_do_not_wedge_gc(tmp_path):
    checkpoint = tmp_path / '.collection.json'
    checkpoint.write_bytes(b'BZh9corrupt-truncated')
    cursor = file_collection.Cursor(tmp_path, '.collection.json', lambda name: len(name) == 2, ('',))
    assert cursor.shard is None and cursor.after == ''
    cursor.close()

    corrupt = tmp_path / 'bad.json'
    corrupt.write_bytes(b'BZh9corrupt-truncated')
    assert file_collection.read_aged_info(corrupt, time.time() + 10) is None


# --- #2302 ---

def test_require_handoff_safe_does_not_open_request_read(file_backed_store):
    store = file_backed_store
    coordinator = WorkerCoordinator(writer=store)
    try:
        def check():
            assert not has_active_request_read(store)
            coordinator.require_handoff_safe()
            assert not has_active_request_read(store)

        coordinator.submit(check).result(5)
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)


def test_finalizer_inherits_caller_work_budget(file_backed_store):
    store = file_backed_store
    coordinator = WorkerCoordinator(writer=store)
    try:
        @finalizer
        def check_budget():
            time.sleep(0.05)
            check_cancellable_work()

        def worker():
            with work_budget(0.01):
                check_budget()

        with pytest.raises(WorkBudgetExceeded):
            coordinator.submit(worker).result(5)
    finally:
        coordinator.shutdown()
        assert coordinator.join(5)


def test_activity_schedule_survives_recoverable_pause_and_stops_on_shutdown():
    work = Activity()
    try:
        scheduled = []

        def fake_submit(target, **kwargs):
            scheduled.append(target)

        work.coordinator.submit = fake_submit
        work.schedule('loop', lambda: Again(5.0))
        turn = scheduled[0]
        work.close_admission('restart')
        assert isinstance(turn(), Again)
        work.resume_restart()
        work.close_admission('idle')
        assert isinstance(turn(), Again)
        work.resume_idle()
        work.close_admission('shutdown')
        assert turn() is None
    finally:
        work.coordinator.shutdown()
        work.coordinator.join(5)


def test_read_snapshot_publish_does_not_double_commit_or_bump_epoch_on_defer(file_backed_store):
    store = file_backed_store
    store.settings.set_setting('k', 'v1')
    epoch_before = store._connection._write_epoch
    with store.read_snapshot() as snap:
        assert snap.store.settings.get_setting('k') == 'v1'
        store.settings.set_setting('k', 'v2')
        epoch_after_write = store._connection._write_epoch
        assert snap.publish(lambda: None, validate_inputs=True) is False
        assert store._connection._write_epoch == epoch_after_write

    commits = []
    orig_finish = store._connection._finish

    def spy_finish(sql, target, *args):
        if sql == 'COMMIT':
            commits.append(sql)
        return orig_finish(sql, target, *args)

    store._connection._finish = spy_finish
    try:
        with store.read_snapshot() as snap:
            assert snap.publish(lambda: store.conn.execute("UPDATE settings SET value='v3' WHERE key='k'")) is True
    finally:
        store._connection._finish = orig_finish
    assert commits == ['COMMIT']
    assert epoch_after_write > epoch_before


def test_request_read_honors_pinned_memo_and_preparation(file_backed_store):
    store = file_backed_store
    store.settings.set_setting('probe', 'a')
    with RequestRead(store).entered():
        with store.read_view(pinned=True) as reader:
            assert reader.conn.in_transaction
            calls = []
            first = reader.memoized_read('key', lambda: calls.append(1) or {'v': 1})
            second = reader.memoized_read('key', lambda: calls.append(2) or {'v': 2})
            assert first == {'v': 1} and second == {'v': 1} and calls == [1]
        with store.read_view(preparation=True) as prep:
            assert hasattr(prep, '_snapshot_reads')
            assert prep.settings.get_setting('probe') == 'a'


def test_file_collection_eviction_prunes_close_callbacks(store, tmp_path):
    before = len(store.conn._close_callbacks)
    for index in range(file_collection._MAX_CURSORS + 4):
        root = tmp_path / f'root-{index}'
        root.mkdir()
        with file_collection.collection(store.conn, root, name='.cursor.json', valid_shard=lambda s: len(s) == 2):
            pass
    added = len(store.conn._close_callbacks) - before
    assert added <= file_collection._MAX_CURSORS


# --- #2303 ---

def test_group_viz_reading_normalizes_partial_play_weights():
    probs, matched, total_recent = group_viz.reading(
        now=1000,
        recent={'a': 1000, 'b': 1000},
        assignments={'a': 'g1', 'b': 'g2'},
        minimum=2,
        play_weights={'a': 0.25, 'b': 0.75},
    )
    assert matched == 2 and total_recent == 2
    assert sum(probs.values()) == pytest.approx(1.0)
    assert probs['g1'] == pytest.approx(0.25)
    assert probs['g2'] == pytest.approx(0.75)


def test_discovery_present_home_tiles_handles_duplicate_album_ids(store):
    artist_id = store.artists.ensure_artist('Artist', provider='youtube', provider_id='UC-dup')
    store.discovery.upsert_discovered_album('MPRE_dup', 'Artist', 'Album', None, 2024, 100, artist_id=artist_id)
    albums, _artists = store.discovery.present_home_tiles(['MPRE_dup', 'MPRE_dup'], [artist_id, artist_id])
    assert 'MPRE_dup' in albums and albums['MPRE_dup']['title'] == 'Album'


def test_with_launch_playlist_preserves_local_only_tracks(store):
    store.tracks.upsert_track('yt1', 'YT Song', 'Artist', None, 180)
    fake_store = SimpleNamespace(
        playlists=SimpleNamespace(get_playlist=lambda pid: SimpleNamespace(id=pid, title='Local Mix')),
        charts=SimpleNamespace(playlist_tracks_detail=lambda pid: [
            {'key': 'local1', 'title': 'Local Track', 'video_id': None, 'available': 1},
            {'key': 'unavail', 'title': 'Offline Track', 'video_id': None, 'available': 0},
            {'key': 'yt1', 'title': 'YT Song', 'video_id': 'yt1', 'available': 1},
        ]),
    )
    boot = home_prepared.with_launch_playlist(fake_store, {}, '42')
    assert [t['key'] for t in boot['launchPlaylist']['tracks']] == ['local1', 'yt1']


def test_radio_candidates_context_uses_weighted_group_vote_without_vector_reads():
    from yt_playlist.rec.radio_candidates import RadioCandidates

    rc = RadioCandidates.__new__(RadioCandidates)
    rc.pools = {'g1': [], 'g2': []}
    rc.centroids = {}
    rc.membership = {'t1': 'g1', 't2': 'g1', 't3': 'g1', 't4': 'g2'}
    rc.group_head = None
    rc.modes = {}
    rc._read_vectors = lambda keys: pytest.fail('Must not read vectors when centroids is empty')
    history = [{'key': 't1'}, {'key': 't2'}, {'key': 't3'}, {'key': 't4'}]
    # g1 has weight 0.8^1 + 0.8^2 + 0.8^3 = 1.952 > g2 weight 0.8^0 = 1.0
    assert rc._context(history) == 'g1'


# --- #2304 ---

def test_vibe_and_enrichment_queries_exclude_out_of_scope_recordings(store):
    account = store.accounts.upsert_account('Main', None, True)
    in_entry = store.tracks.upsert_track('in-vid', 'In Scope', 'Artist', None, 180, library=True)
    in_rec = store.tracks.catalog_subject(in_entry)['recording_id']
    # Out-of-scope catalog recording: not saved, no eligible listen, not in collection album, not discovery.
    out_rec = store.conn.execute(
        "INSERT INTO recordings(identity_key,title,artist,has_saved_source,has_eligible_listen,in_collection_album) "
        "VALUES ('out-of-scope|artist','Out','Artist',0,0,0)"
    ).lastrowid
    with store.conn:
        # Give the excluded recording the same current credits, so scope is
        # the only reason it cannot become a donor.
        from yt_playlist.repos import track_sources
        out_entry = track_sources.create(store.conn, out_rec, 'out-vid', None, 'Out', 'Artist', notify=False)
        artist = store.artists.track_credits(in_entry)[0]['artist_id']
        store.conn.execute("INSERT INTO entry_artists VALUES (?,0,?,'Artist','fixture')", (out_entry, artist))
        # Retry state on out-of-scope recording must not appear in retry_status_inputs.
        store.conn.execute(
            "INSERT INTO enrichment_provider_state(recording_id,provider,cycle,status,failures,at,retry_at,error) "
            "VALUES (?,'discogs',-1,'retry',1,10,20,'err')", (out_rec,))
        # Measured vibes on both recordings: training_rows and ranked must exclude out_rec.
        m_in = store.conn.execute(
            "INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest,measured_at) "
            "VALUES (?,'relax',0.8,1.0,'audio_measurement','d1',1)", (in_rec,)).lastrowid
        m_out = store.conn.execute(
            "INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest,measured_at) "
            "VALUES (?,'relax',0.99,1.0,'audio_measurement','d2',1)", (out_rec,)).lastrowid
        store.conn.executemany(
            "INSERT INTO recording_vibes(recording_id,vibe,score,support,source,measurement_id) "
            "VALUES (?,'relax',?,1.0,'audio_measurement',?)",
            [(in_rec, 0.8, m_in), (out_rec, 0.99, m_out)],
        )
    assert store.enrichment_state.repository.retry_status_inputs() is None
    artists = {row[0] for row in store.conn.execute('SELECT artist_id FROM entry_artists WHERE entry_id=?', (in_entry,))}
    groups = vibe_model_queries.training_rows(store.conn, ('relax', 'release'), 10, artists)
    assert [r['recording_id'] for r in groups['relax']] == [in_rec]
    assert groups['release'] == []
    assert [r['recording_id'] for r in store.vibe_predictions.repository.ranked('relax', 10)] == [in_rec]


def test_chunked_in_queries_handle_over_1000_parameters(store):
    keys = [f'missing-key-{i}' for i in range(1200)]
    ids = list(range(1, 1201))
    assert group_neighbor_inputs.recording_descriptions(store.conn, keys) == {}
    assert group_neighbor_inputs.measured_vibe_fits(store.conn, ids) == {}
    assert live_group_queries.member_keys(store.conn, keys) == {}
    assert catalog_artist_evidence.source_credits(store.conn, ids) == {}
    assert store.vibe_predictions.repository.joint_album_facts(keys) == ({}, {})


# --- #2305 ---

def test_local_identification_reconsider_and_resolve_never_raise_stop_iteration():
    row = {'duration': 180, 'recording_tag': 'other-mbid', 'rejected_recordings': ['sel-mbid']}
    evidence = {
        'reason': 'metadata_pending',
        'selected': 'sel-mbid',
        'candidates': [
            {'recording_id': 'sel-mbid', 'acoustid_id': 'aid', 'title': 'Song', 'artist': 'Artist',
             'duration': 180, 'score': 0.99, 'contender': True, 'confirmable': False},
        ],
    }
    reconsidered = local_identification.reconsider_evidence(evidence, row)
    assert reconsidered['reason'] != 'metadata_pending'
    resolved = local_identification.resolve_evidence(evidence, row, store=SimpleNamespace(settings=None))
    assert resolved['identity_evidence']['reason'] == 'rejected'
    assert resolved['identity_evidence']['selected'] is None


def test_neighbors_many_matches_single_neighbors(store):
    with store.conn:
        r1 = store.conn.execute("INSERT INTO recordings(identity_key,title,artist) VALUES ('k1','T1','A')").lastrowid
        r2 = store.conn.execute("INSERT INTO recordings(identity_key,title,artist) VALUES ('k2','T2','A')").lastrowid
        r3 = store.conn.execute("INSERT INTO recordings(identity_key,title,artist) VALUES ('k3','T3','A')").lastrowid
        recording_neighbor_edges.update_pairs(store.conn, put=[
            (r1, r2, 0.9, 1.0, b'\x00' * 32, 1.0),
            (r1, r3, 0.7, 0.8, b'\x00' * 32, 1.0),
        ])
    batched = recording_neighbor_edges.neighbors_many(store.conn, [r1, r2, r3], limit=10)
    for rid in (r1, r2, r3):
        assert batched[rid] == recording_neighbor_edges.neighbors(store.conn, rid, limit=10)
