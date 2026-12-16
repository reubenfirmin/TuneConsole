"""Focused regression checks for #2225 (mtime and backlog drain) and #2226 (alternatives and receipts)."""
from dataclasses import replace
import json
import os
from pathlib import Path
import struct
import time

import pytest

from tests.store_fixture_support import _file_consumer_store, bounded_consumer_schema
from yt_playlist.core import collection_recovery, fao, file_collection, recommendation_content
from yt_playlist.repos import embedding_files, embeddings, metadata_runtime_files, profile_files, recommendation_outputs
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.recommendation_files import RecommendationFiles
from yt_playlist.repos import metadata_file_writes, recommendation_file_writes


@pytest.fixture(scope='module')
def _schema():
    with bounded_consumer_schema((('rock', 'Rock'), ('jazz', 'Jazz'))) as source:
        yield source


@pytest.fixture
def store(tmp_path, _schema):
    with _file_consumer_store(tmp_path, _schema) as database:
        try:
            yield database
        finally:
            database.retention.close()


def _set_times(path, *, mtime_s, ctime_s):
    with fao.read(path) as content:
        data, info = content.read(), content.info
    fao.write(path, fao.Content(data, metadata=replace(
        info, mtime_ns=int(mtime_s * 10**9), ctime_ns=int(ctime_s * 10**9))))


def test_fao_write_preserves_os_mtime(tmp_path):
    path = tmp_path / 'sample.json'
    fao.write(path, b'{"ok":true}')
    old_mtime = time.time() - 3600
    _set_times(path, mtime_s=old_mtime, ctime_s=time.time())
    assert abs(path.stat().st_mtime - old_mtime) < 1.0
    assert abs(fao.read(path).info.mtime_ns / 1e9 - old_mtime) < 1.0


def test_2225_embeddings_drain_full_backlog_with_mtime_grace(store):
    now = time.time()
    for index in range(3):
        store.tracks.upsert_track(f'song-{index}', f'Song {index}', 'Artist', '', 180)
    keys = [row[0] for row in store.conn.execute('SELECT identity_key FROM recordings ORDER BY id')]
    root = embedding_files.directory(store.conn)

    # Age 39 superseded chunks by mtime while keeping their ctime fresh.
    old_paths = []
    for step in range(40):
        vec = struct.pack('=ff', float(step) + 0.1, 0.25)
        store.embeddings.replace('rec_vectors', [(keys[0], vec)], {})
        current = next(embedding_files.references(store.conn))
        if step < 39:
            old_paths.append(current)
    active = next(embedding_files.references(store.conn))
    for path in old_paths:
        _set_times(path, mtime_s=now - 20 * 60, ctime_s=now)

    # Also create one fresh unowned chunk (5 min mtime, old ctime) that must stay retained.
    fresh_unowned = root / 'recording' / 'aa' / ('aa' + '0' * 62 + '.bin')
    fao.write(fresh_unowned, b'fresh-unowned')
    _set_times(fresh_unowned, mtime_s=now - 5 * 60, ctime_s=now - 40 * 86400)

    # Respect .readers.lock when a snapshot is held.
    with store.read_view():
        assert store.retention.collect_embeddings(now) == 0
    assert all(path.exists() for path in old_paths)

    # End the first turn after one slice, then let normal maintenance resume the scan.
    removed = store.retention.embeddings.collect(now, slice_limit=64, max_seconds=0)
    assert store.retention.embeddings_pending()
    for _ in range(len(old_paths)):
        removed += store.retention.collect_embeddings(now)
        if not store.retention.embeddings_pending():
            break
    assert removed == len(old_paths)
    assert not store.retention.embeddings_pending()
    assert not any(path.exists() for path in old_paths)
    assert active.is_file()
    assert fresh_unowned.is_file()
    assert embeddings.rows(store.conn, 'rec_vectors') == [(keys[0], struct.pack('=ff', 39.1, 0.25))]


def test_2225_pending_stage_files_expire_after_one_hour_by_mtime(store):
    now = time.time()
    root = embedding_files.directory(store.conn)
    root.mkdir(parents=True, exist_ok=True)
    old_stage = root / '.fao-pending-old'
    fresh_stage = root / '.fao-pending-fresh'
    old_stage.write_bytes(b'old')
    fresh_stage.write_bytes(b'fresh')
    os.utime(old_stage, (now - 3700, now - 3700))
    os.utime(fresh_stage, (now - 600, now - 600))

    store.retention.maintain_managed_files(now)
    assert not old_stage.exists()
    assert fresh_stage.exists()


def test_2225_and_2226_recommendation_orphans_delete_files_and_receipts(store):
    now = time.time()
    root = recommendation_outputs.directory(store.conn)
    files = RecommendationFiles(root)
    encoded = recommendation_content.encode('listening_chunk', '0', {'items': [1, 2, 3]})
    integrity = files.describe(encoded)

    with atomic_write(store):
        live_id = recommendation_file_writes.reserve(
            store.conn, 'listening_output_files', 'listening_chunk', 'live', integrity)
        old_ready_id = recommendation_file_writes.reserve(
            store.conn, 'listening_output_files', 'listening_chunk', 'old-ready', integrity)
        old_pending_id = recommendation_file_writes.reserve(
            store.conn, 'listening_output_files', 'listening_chunk', 'old-pending', integrity)
        fresh_pending_id = recommendation_file_writes.reserve(
            store.conn, 'listening_output_files', 'listening_chunk', 'fresh-pending', integrity)

    live_ref = files.publish_reserved(live_id, encoded, expected=integrity)
    old_ready_ref = files.publish_reserved(old_ready_id, encoded, expected=integrity)
    old_pending_ref = files.publish_reserved(old_pending_id, encoded, expected=integrity)
    fresh_pending_ref = files.publish_reserved(fresh_pending_id, encoded, expected=integrity)

    with atomic_write(store):
        recommendation_file_writes.complete(
            store.conn, live_id, 'listening_output_files', 'listening_chunk', 'live', live_ref)
        recommendation_file_writes.complete(
            store.conn, old_ready_id, 'listening_output_files', 'listening_chunk', 'old-ready', old_ready_ref)
        # Protect live_id via a display manifest.
        from yt_playlist.repos import publication_files
        publication_files.save(store.conn, 'prepared_listening:test', {
            'files': [[1, 'listening_chunk', 'live', live_ref[0], live_ref[1], live_ref[2]]],
        })

    _set_times(Path(old_ready_ref[0]), mtime_s=now - 20 * 60, ctime_s=now)
    _set_times(Path(old_pending_ref[0]), mtime_s=now - 20 * 60, ctime_s=now)
    _set_times(Path(fresh_pending_ref[0]), mtime_s=now - 5 * 60, ctime_s=now - 40 * 86400)

    collector = store.group_evidence.output_collector()
    try:
        while True:
            progress = store.group_evidence.collect_output_files(collector)
            if not progress.pending or progress.blocked:
                break
    finally:
        collector.close()

    assert Path(live_ref[0]).is_file()
    assert Path(fresh_pending_ref[0]).is_file()
    assert not Path(old_ready_ref[0]).exists()
    assert not Path(old_pending_ref[0]).exists()

    remaining_ids = {
        row[0] for row in store.conn.execute(
            "SELECT file_address FROM collection_file_writes WHERE kind='recommendation-output'"
        )
    }
    assert live_id in remaining_ids
    assert fresh_pending_id in remaining_ids
    assert old_ready_id not in remaining_ids
    assert old_pending_id not in remaining_ids


def test_2226_alternatives_keep_only_most_recent_and_prune_superseded_receipts(store):
    now = time.time()
    entry_id = store.tracks.upsert_track('vid-1', 'Track', 'Artist', 'Album', 200)
    recording_id, identity_key = store.conn.execute(
        'SELECT r.id,r.identity_key FROM track_sources t JOIN recordings r ON r.id=t.recording_id WHERE t.id=?',
        (entry_id,)).fetchone()
    state = store.enrichment_state

    # Record three successive provider answers for the same (recording, provider).
    state.record_enrichment_attempt(identity_key, 'musicbrainz', {'year': '2000'},
                                    now=now - 3600, video_id='vid-1', run_id='r1')
    state.record_enrichment_attempt(identity_key, 'musicbrainz', {'year': '2001'},
                                    now=now - 2400, video_id='vid-1', run_id='r2')
    state.record_enrichment_attempt(identity_key, 'musicbrainz', {'year': '2002'},
                                    now=now - 1800, video_id='vid-1', run_id='r3')

    # Only the most recent answer is selected=1 immediately on complete().
    selected_rows = store.conn.execute(
        "SELECT file_address,selected FROM collection_file_writes "
        "WHERE kind='runtime-metadata' AND receipt_subkind='alternatives' ORDER BY id"
    ).fetchall()
    assert len(selected_rows) == 3
    assert [row[1] for row in selected_rows] == [0, 0, 1]
    old_ids = [selected_rows[0][0], selected_rows[1][0]]
    current_id = selected_rows[2][0]

    # Simulate legacy installed bug: force one old alternative back to selected=1 and delete the
    # other's on-disk file so both legacy paths are exercised by expire_provider_alternatives().
    with atomic_write(store):
        store.conn.execute(
            "UPDATE collection_file_writes SET selected=1 WHERE kind='runtime-metadata' AND file_address=?",
            (old_ids[0],))
    root = metadata_runtime_files.directory(store.conn)
    old_path_0 = root / 'by-id' / f'{old_ids[0] % 256:02x}' / f'{old_ids[0]}.json'
    old_path_1 = root / 'by-id' / f'{old_ids[1] % 256:02x}' / f'{old_ids[1]}.json'
    current_path = root / 'by-id' / f'{current_id % 256:02x}' / f'{current_id}.json'
    old_path_1.unlink()  # Already deleted on disk, leaving a dead selected=0 row.

    state.expire_provider_alternatives(now)

    assert not old_path_0.exists()
    assert current_path.is_file()
    remaining = [tuple(row) for row in store.conn.execute(
        "SELECT file_address,selected FROM collection_file_writes "
        "WHERE kind='runtime-metadata' AND receipt_subkind='alternatives'"
    ).fetchall()]
    assert remaining == [(current_id, 1)]
    # Current provider answer remains readable.
    attempts = state.enrichment_provider_state(recording_id)
    assert attempts['musicbrainz']['fields']['year'] == '2002'


def test_2226_collection_and_pending_receipts_cleanup(store):
    now = time.time()
    store.playlist_recipes.set_recipe('P', {'model': 'v1'}, 1)
    first_path = Path(store.conn.execute(
        "SELECT recipe_recovery_filename FROM playlist_scopes WHERE id='P'").fetchone()[0])
    first_id = int(first_path.stem)
    store.playlist_recipes.set_recipe('P', {'model': 'v2'}, 2)
    _set_times(first_path, mtime_s=now - 20 * 60, ctime_s=now)

    # Also insert a file-less abandoned pending receipt and a dead listening-evidence row.
    with atomic_write(store):
        abandoned_pending_id = store.conn.execute(
            'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status) '
            "VALUES ('profile','recording',?,100,'pending')", ('a' * 64,)).lastrowid
        dead_evidence_id = store.conn.execute(
            'INSERT INTO collection_file_writes(kind,receipt_subkind,owner_id,content_digest,byte_size,file_status,selected) '
            "VALUES ('listening-evidence','artifact','gone',?,100,'ready',0)",
            ('b' * 64,)).lastrowid

    # Collection cleanup deletes the unowned file AND its collection_file_writes row.
    while True:
        store.retention.maintain_collection_recovery()
        if not store.retention.collection_recovery_pending():
            break
    assert not first_path.exists()
    assert store.conn.execute('SELECT 1 FROM collection_file_writes WHERE id=?', (first_id,)).fetchone() is None

    # Managed retention records the pending watermark at `now`, cleans dead listening-evidence immediately,
    # keeps abandoned_pending_id until 1 hour passes, then deletes it cleanly.
    store.retention.maintain_managed_files(now)
    assert store.conn.execute('SELECT 1 FROM collection_file_writes WHERE id=?', (dead_evidence_id,)).fetchone() is None
    assert store.conn.execute('SELECT 1 FROM collection_file_writes WHERE id=?', (abandoned_pending_id,)).fetchone() is not None

    store.retention.maintain_managed_files(now + file_collection.PENDING_STAGE_GRACE_SECONDS + 1)
    assert store.conn.execute('SELECT 1 FROM collection_file_writes WHERE id=?', (abandoned_pending_id,)).fetchone() is None
    # Sentinel row id=0 is untouched and FK / integrity checks stay clean.
    assert store.conn.execute('SELECT id FROM collection_file_writes WHERE id=0').fetchone()[0] == 0
    assert [row[0] for row in store.conn.execute('PRAGMA integrity_check')] == ['ok']
    assert store.conn.execute('PRAGMA foreign_key_check').fetchone() is None


def test_2226_busy_reader_lease_preserves_metadata_receipt_until_released(store):
    now = time.time()
    entry_id = store.tracks.upsert_track('vid-busy', 'Track', 'Artist', 'Album', 200)
    _, identity_key = store.conn.execute(
        'SELECT r.id,r.identity_key FROM track_sources t JOIN recordings r ON r.id=t.recording_id WHERE t.id=?',
        (entry_id,)).fetchone()
    state = store.enrichment_state
    state.record_enrichment_attempt(identity_key, 'musicbrainz', {'year': '2000'},
                                    now=now - 3600, video_id='vid-busy', run_id='r1')
    state.record_enrichment_attempt(identity_key, 'musicbrainz', {'year': '2001'},
                                    now=now - 1800, video_id='vid-busy', run_id='r2')
    old_id = store.conn.execute(
        "SELECT file_address FROM collection_file_writes "
        "WHERE kind='runtime-metadata' AND receipt_subkind='alternatives' AND selected=0"
    ).fetchone()[0]
    root = metadata_runtime_files.directory(store.conn)
    old_path = root / 'by-id' / f'{old_id % 256:02x}' / f'{old_id}.json'
    _set_times(old_path, mtime_s=now - 3600, ctime_s=now)

    # Hold an active FAO lease on the superseded file; deletion must decline and keep the SQL receipt.
    with fao.read(old_path):
        state.expire_provider_alternatives(now)
        assert old_path.is_file()
        assert store.conn.execute(
            "SELECT 1 FROM collection_file_writes WHERE kind='runtime-metadata' AND file_address=?",
            (old_id,)).fetchone() is not None

    # Once the lease releases, both file and receipt are removed.
    state.expire_provider_alternatives(now)
    assert not old_path.exists()
    assert store.conn.execute(
        "SELECT 1 FROM collection_file_writes WHERE kind='runtime-metadata' AND file_address=?",
        (old_id,)).fetchone() is None


def test_2226_detached_ready_recommendation_receipts_reclaimed_without_touching_active_or_recent(store):
    from yt_playlist.core import recommendation_content

    now = time.time()
    rec_root = Path(store._db_path).resolve().with_name(Path(store._db_path).name + '.recommendations')
    with atomic_write(store):
        # 1. File-less detached ready recommendation-output receipt -> must be deleted cleanly.
        fileless_id = store.conn.execute(
            'INSERT INTO collection_file_writes(kind,subject_id,receipt_subkind,owner_id,owner_revision,content_digest,byte_size,file_status) '
            "VALUES ('recommendation-output',90001,'prepared_outputs','home','0',?,100,'ready')",
            ('c' * 64,)).lastrowid
        # 2. Detached ready receipt with a RECENT file (< 15 min) -> must survive.
        recent_id = store.conn.execute(
            'INSERT INTO collection_file_writes(kind,subject_id,receipt_subkind,owner_id,owner_revision,content_digest,byte_size,file_status) '
            "VALUES ('recommendation-output',90002,'prepared_outputs','home','1',?,100,'ready')",
            ('d' * 64,)).lastrowid
        # 3. Detached ready receipt with an EXPIRED file (> 15 min) under active FAO lease -> survives while leased.
        leased_id = store.conn.execute(
            'INSERT INTO collection_file_writes(kind,subject_id,receipt_subkind,owner_id,owner_revision,content_digest,byte_size,file_status) '
            "VALUES ('recommendation-output',90003,'prepared_outputs','home','2',?,100,'ready')",
            ('e' * 64,)).lastrowid

    recent_addr = store.conn.execute('SELECT file_address FROM collection_file_writes WHERE id=?', (recent_id,)).fetchone()[0]
    leased_addr = store.conn.execute('SELECT file_address FROM collection_file_writes WHERE id=?', (leased_id,)).fetchone()[0]
    recent_path = recommendation_content.record_path(rec_root, recent_addr)
    leased_path = recommendation_content.record_path(rec_root, leased_addr)
    fao.write(recent_path, b'recent-rec')
    fao.write(leased_path, b'leased-rec')
    _set_times(recent_path, mtime_s=now - 60, ctime_s=now)
    _set_times(leased_path, mtime_s=now - 3600, ctime_s=now)

    with fao.read(leased_path):
        store.retention.maintain_managed_files(now)
        # File-less detached receipt is deleted; recent and leased receipts survive.
        assert store.conn.execute('SELECT 1 FROM collection_file_writes WHERE id=?', (fileless_id,)).fetchone() is None
        assert store.conn.execute('SELECT 1 FROM collection_file_writes WHERE id=?', (recent_id,)).fetchone() is not None
        assert store.conn.execute('SELECT 1 FROM collection_file_writes WHERE id=?', (leased_id,)).fetchone() is not None
        assert recent_path.is_file() and leased_path.is_file()

    # Once lease releases, expired detached file and its receipt are both removed; recent still survives.
    store.retention.maintain_managed_files(now)
    assert not leased_path.exists()
    assert store.conn.execute('SELECT 1 FROM collection_file_writes WHERE id=?', (leased_id,)).fetchone() is None
    assert store.conn.execute('SELECT 1 FROM collection_file_writes WHERE id=?', (recent_id,)).fetchone() is not None
    assert store.conn.execute('PRAGMA foreign_key_check').fetchone() is None


def test_2226_dead_receipt_queries_use_index_order_without_temp_btree(store):
    managed_repo = store.retention.managed.repository
    enrichment_repo = store.enrichment_state.repository
    reader_calls = [
        ('detached_recommendation_receipts', lambda repo: repo.detached_recommendation_receipts(0, limit=256)),
        ('unselected_evidence_receipts', lambda repo: repo.unselected_evidence_receipts(limit=256)),
    ]
    for name, fn in reader_calls:
        captured = []
        with store.read_view() as view:
            view.conn.set_trace_callback(captured.append)
            try:
                assert fn(view.retention.managed.repository) == []
            finally:
                view.conn.set_trace_callback(None)
        selects = [sql for sql in captured if sql.lstrip().upper().startswith('SELECT ')]
        assert len(selects) == 1, f'{name} emitted unexpected queries: {captured}'
        plan = [row['detail'] for row in store.conn.execute('EXPLAIN QUERY PLAN ' + selects[0]).fetchall()]
        joined = ' | '.join(plan)
        assert any(ix in joined for ix in (
            'ix_collection_file_writes_detached_rec',
            'ix_collection_file_writes_unselected_ready',
            'ix_collection_file_address',
        )), f'{name} plan: {joined}'
        assert 'TEMP B-TREE' not in joined.upper(), f'{name} triggered temp B-tree sort: {joined}'

    captured = []
    with store.read_view() as view:
        view.conn.set_trace_callback(captured.append)
        try:
            assert view.enrichment_state.repository.unselected_metadata_receipts(limit=256) == []
        finally:
            view.conn.set_trace_callback(None)
    selects = [sql for sql in captured if sql.lstrip().upper().startswith('SELECT ')]
    assert len(selects) == 1, f'unselected_metadata_receipts emitted unexpected queries: {captured}'
    plan = [row['detail'] for row in store.conn.execute('EXPLAIN QUERY PLAN ' + selects[0]).fetchall()]
    joined = ' | '.join(plan)
    assert any(ix in joined for ix in (
        'ix_collection_file_writes_unselected_ready',
        'ix_collection_file_address',
    )), f'unselected_metadata_receipts plan: {joined}'
    assert 'TEMP B-TREE' not in joined.upper(), f'unselected_metadata_receipts triggered temp B-tree sort: {joined}'


def test_2260_managed_file_lifecycle_runs_under_background_worker_coordinator(store):
    from yt_playlist.core.activity import Activity
    from yt_playlist.core.worker_coordinator import BACKGROUND

    now = 5_000_000.0
    expired_mtime = now - 7200

    with atomic_write(store):
        ev_id = store.conn.execute(
            "INSERT INTO collection_file_writes(kind,receipt_subkind,owner_id,content_digest,byte_size,file_status,selected) "
            "VALUES('listening-evidence','artifact','ev1',?,8,'ready',0)",
            ('a' * 64,),
        ).lastrowid
        rec_id = store.conn.execute(
            "INSERT INTO collection_file_writes(kind,subject_id,receipt_subkind,owner_id,owner_revision,content_digest,byte_size,file_status) "
            "VALUES('recommendation-output',90010,'prepared_outputs','home','0',?,9,'ready')",
            ('b' * 64,),
        ).lastrowid
        pending_id = store.conn.execute(
            "INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status,selected) "
            "VALUES('profile','recording',?,16,'pending',0)",
            ('c' * 64,),
        ).lastrowid

    rec_addr = store.conn.execute('SELECT file_address FROM collection_file_writes WHERE id=?', (rec_id,)).fetchone()[0]
    ev_root = Path(store._db_path).resolve().with_name(Path(store._db_path).name + '.evidence')
    ev_path = ev_root / 'artifact' / f'{ev_id % 256:02x}' / f'{ev_id}.json'
    fao.write(ev_path, b'{"ev":1}')
    _set_times(ev_path, mtime_s=expired_mtime, ctime_s=now)

    rec_root = Path(store._db_path).resolve().with_name(Path(store._db_path).name + '.recommendations')
    rec_path = recommendation_content.record_path(rec_root, rec_addr)
    fao.write(rec_path, b'{"rec":1}')
    _set_times(rec_path, mtime_s=expired_mtime, ctime_s=now)

    activity = Activity()
    activity.coordinator.writer = store
    try:
        # First pass records pending watermark and prunes dead ready evidence/recommendation receipts.
        activity.start_worker(
            lambda: store.retention.maintain_managed_files(now),
            name='rec: managed file lifecycle',
            worker='retention_maintenance',
            priority=BACKGROUND,
        ).result(timeout=10)
        # Second pass after grace window prunes pending receipts up to watermark.
        activity.start_worker(
            lambda: store.retention.maintain_managed_files(now + 4000),
            name='rec: managed file lifecycle',
            worker='retention_maintenance',
            priority=BACKGROUND,
        ).result(timeout=10)
    finally:
        activity.close_admission('shutdown')
        activity.wait(5)
        activity.coordinator.shutdown()

    assert not ev_path.exists()
    assert not rec_path.exists()
    for row_id in (ev_id, rec_id, pending_id):
        assert store.conn.execute('SELECT 1 FROM collection_file_writes WHERE id=?', (row_id,)).fetchone() is None
