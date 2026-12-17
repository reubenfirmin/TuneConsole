"""Regression coverage for #2624 small-file packing, sparse profile coalescing, and guarded VACUUM."""
import time

import pytest

from tests.store_fixture_support import _file_consumer_store, bounded_consumer_schema
from yt_playlist.core import fao, file_paths, sqlite_lifecycle
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.migrations import schema_definition
from yt_playlist.repos import metadata_runtime_files, profile_files
from yt_playlist.repos.state_document_files import PLAYBACK, REDIRECTS


@pytest.fixture(scope='module')
def _schema():
    with bounded_consumer_schema((('rock', 'Rock'),)) as source:
        yield source


@pytest.fixture
def store(tmp_path, _schema):
    with _file_consumer_store(tmp_path, _schema) as database:
        try:
            yield database
        finally:
            database.retention.close()


def _age_files(paths, seconds=20 * 60):
    cutoff = time.time() - seconds
    for path in paths:
        with fao.read(path) as content:
            data, info = content.read(), content.info
        from dataclasses import replace
        fao.write(path, fao.Content(data, metadata=replace(
            info,
            mtime_ns=int(cutoff * 1e9),
            ctime_ns=int(cutoff * 1e9),
        )))


def test_2624_schema_contract_and_pack_columns(store):
    schema_definition.validate(store.conn)
    columns = {row[1] for row in store.conn.execute('PRAGMA table_info(collection_file_writes)')}
    assert {'pack_file_id', 'pack_offset', 'pack_length'} <= columns


def test_2624_packs_runtime_metadata_and_state_documents_and_reclaims_loose_files(store):
    loose_rt = []
    loose_redirect = []
    loose_playback = []
    with atomic_write(store):
        for i in range(4):
            rt_path = metadata_runtime_files.publish(
                store.conn, 'choices', (i + 1,), 1, {'value': f'Rock-{i}'},
            )
            loose_rt.append(rt_path)
            rd_id = REDIRECTS.write(store.conn, f'artist:{i + 1}', {'target': i + 10})
            loose_redirect.append(file_paths.sharded_id_path(
                rd_id, root=REDIRECTS.directory(store.conn)))
            pb_id = PLAYBACK.write(store.conn, f'event:{i + 100}', {'ok': True, 'idx': i})
            loose_playback.append(file_paths.sharded_id_path(
                pb_id, root=PLAYBACK.directory(store.conn)))

    packed = store.retention.managed.pack_small_files(min_files=2)
    assert packed == 12

    for i in range(4):
        assert metadata_runtime_files.read(store.conn, 'choices', (i + 1,), 1) == {'value': f'Rock-{i}'}
        assert REDIRECTS.read(store.conn, f'artist:{i + 1}') == {'target': i + 10}
        assert PLAYBACK.read(store.conn, f'event:{i + 100}') == {'ok': True, 'idx': i}

    # Loose files are no longer retained once packed; the pack containers ARE retained.
    _age_files([*loose_rt, *loose_redirect, *loose_playback])
    removed = store.retention.maintain_managed_files(time.time() + 1)
    assert removed >= 12
    assert all(not p.exists() for p in (*loose_rt, *loose_redirect, *loose_playback))

    for i in range(4):
        assert metadata_runtime_files.read(store.conn, 'choices', (i + 1,), 1) == {'value': f'Rock-{i}'}
        assert REDIRECTS.read(store.conn, f'artist:{i + 1}') == {'target': i + 10}
        assert PLAYBACK.read(store.conn, f'event:{i + 100}') == {'ok': True, 'idx': i}


def test_2624_coalesces_sparse_profile_packs(store):
    values = []
    old_pack_ids = set()
    with atomic_write(store):
        for i in range(6):
            tid = store.tracks.upsert_track(f'p_{i}', f'Song {i}', 'Artist', 'Album', 180)
            rid = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (tid,)).fetchone()[0]
            key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (rid,)).fetchone()[0]
            import hashlib, json
            raw = json.dumps({'vibes': {'fits': {}}, 'seq': i}, separators=(',', ':'), sort_keys=True)
            digest = hashlib.sha256(raw.encode()).hexdigest()
            values.append((key, rid, raw, 'v1', digest))

    # Write 6 separate 1-row packs directly to simulate fragmented updates.
    for val in values:
        refs = store.retention.profiles._write('recording', [val])
        store.retention.profiles.repository.publish_recordings(
            [(val[0], val[2], val[3], val[4])], 100.0 + len(old_pack_ids), references=refs,
        )
        old_pack_ids.add(refs[0][6])
    assert len(old_pack_ids) == 6

    moved = store.retention.profiles.coalesce_sparse_packs(min_rows=8, min_packs=2)
    assert moved == 6
    new_pack_ids = {
        row[0] for row in store.conn.execute(
            'SELECT DISTINCT musical_profile_file_id FROM recordings WHERE musical_profile_file_id IS NOT NULL'
        )
    }
    assert len(new_pack_ids) == 1
    assert new_pack_ids.isdisjoint(old_pack_ids)
    for key, _rid, raw, _ver, _dig in values:
        assert profile_files.read(store.conn, 'recording', key) == raw


def test_2624_compact_sparse_database_vacuums_freed_pages(tmp_path):
    db_path = tmp_path / 'bloat.db'
    from yt_playlist.core import sqlite as sqlite3
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute('CREATE TABLE items (id INTEGER PRIMARY KEY, body TEXT)')
        conn.executemany('INSERT INTO items(body) VALUES (?)', [('x' * 1000,) for _ in range(1500)])
        conn.commit()
        before_size = db_path.stat().st_size
        conn.execute('DELETE FROM items WHERE id % 5 <> 0')
        conn.commit()
        # With auto_vacuum=NONE, freelist pages hold ~80% of file size.
        result = sqlite_lifecycle.compact_sparse_database(
            conn, min_reclaim_bytes=64 * 1024, min_unused_ratio=0.15,
        )
        assert result['vacuumed'] is True
        assert result['after_bytes'] < before_size * 0.5
        assert db_path.stat().st_size < before_size * 0.5
    finally:
        conn.close()


def test_2624_pack_small_files_succeeds_inside_worker_coordinator_turn(store):
    from yt_playlist.core.worker_coordinator import WorkerCoordinator

    with atomic_write(store):
        for i in range(4):
            metadata_runtime_files.publish(store.conn, 'choices', (i + 1,), 1, {'value': f'Rock-{i}'})
            REDIRECTS.write(store.conn, f'artist:{i + 1}', {'target': i + 10})
            PLAYBACK.write(store.conn, f'event:{i + 100}', {'ok': True, 'idx': i})

    coordinator = WorkerCoordinator(store)
    try:
        packed = coordinator.submit(
            lambda: store.retention.managed.pack_small_files(min_files=2),
            name='managed-file-lifecycle-test',
        ).result(timeout=10)
    finally:
        coordinator.shutdown()
        assert coordinator.join(10)
    assert packed == 12
