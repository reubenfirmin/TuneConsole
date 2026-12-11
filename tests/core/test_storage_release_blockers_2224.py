"""Regression tests for release-blocking storage, churn, retention, and WAL fixes (#2224, #2231, #2372, #2373, #2374)."""
import os
import sqlite3
from types import SimpleNamespace

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.core import fao, file_collection, file_paths, sqlite_lifecycle
from yt_playlist.core.metadata_file_contract import describe
from yt_playlist.rec import progressive
from yt_playlist.repos import embedding_files, metadata_file_writes
from yt_playlist.web import radio_persistence
from yt_playlist.web.radio_state import Phase, Session


def test_device_generated_playlist_edits_do_not_bump_evidence_and_ordinary_append_is_incremental(file_backed_store):
    store = file_backed_store
    entries = []
    for i in range(10):
        eid = store.tracks.upsert_track(f'vid-{i}', f'Song {i}', 'Artist', None, 180)
        rid = store.tracks.recording_for_source(f'vid-{i}')
        entries.append((eid, rid, None))
    gen_pid = store.playlists.create_device_playlist('On Air', entries[:5], generated=True)
    rev = store.conn.execute('SELECT local_revision FROM playlists WHERE id=?', (gen_pid,)).fetchone()[0]

    ev_before = int(store.settings.get_setting('recommendation_evidence_revision') or '0')
    rf_before = int(store.settings.get_setting('recommendation_refresh_revision') or '0')
    assert store.playlists.edit_device_playlist(gen_pid, rev, 'append', added=[entries[5]])
    assert int(store.settings.get_setting('recommendation_evidence_revision') or '0') == ev_before
    assert int(store.settings.get_setting('recommendation_refresh_revision') or '0') == rf_before

    rev2 = store.conn.execute('SELECT local_revision FROM playlists WHERE id=?', (gen_pid,)).fetchone()[0]
    first_occ = store.conn.execute(
        'SELECT id FROM playlist_items WHERE playlist_id=? ORDER BY position LIMIT 1', (gen_pid,)
    ).fetchone()[0]
    assert store.playlists.edit_device_playlist(gen_pid, rev2, 'truncate_after', occurrence=first_occ)
    assert int(store.settings.get_setting('recommendation_evidence_revision') or '0') == ev_before
    assert store.conn.execute('SELECT COUNT(*) FROM playlist_items WHERE playlist_id=?', (gen_pid,)).fetchone()[0] == 1

    # Ordinary device playlist append inserts only the new suffix row (+1, not 2N+1)
    ord_pid = store.playlists.create_device_playlist('My Mix', entries[:5], generated=False)
    ord_rev = store.conn.execute('SELECT local_revision FROM playlists WHERE id=?', (ord_pid,)).fetchone()[0]
    ev_ord = int(store.settings.get_setting('recommendation_evidence_revision') or '0')
    assert store.playlists.edit_device_playlist(ord_pid, ord_rev, 'append', added=[entries[5]])
    assert int(store.settings.get_setting('recommendation_evidence_revision') or '0') == ev_ord + 1


def test_artist_invalidation_respects_cooldown_and_embedding_pack_reuse(tmp_path, monkeypatch):
    previous = {'rows': 20000, 'at': 1000.0, 'config': ('svd', 128, '0', '0')}
    config = ('svd', 128, '0', '0')
    # Cleared artist_fitted does not force immediate rebuild before cooldown elapses
    assert not progressive.full_due_values(
        previous, config, 'fit-1', None, 0, 0, 1000.0 + progressive.ARTIST_REBUILD_COOLDOWN_SECONDS - 1
    )
    assert progressive.full_due_values(
        previous, config, 'fit-1', None, 0, 0, 1000.0 + progressive.ARTIST_REBUILD_COOLDOWN_SECONDS
    )
    # Missing recording fit still rebuilds immediately
    assert progressive.full_due_values(previous, config, '', 'afit-1', 0, 0, 1001.0)

    root = tmp_path / 'embeddings'
    vec = b'\x00\x00\x80\x3f' * 4
    rows = [(1, vec, 1000.0, 1)]
    first = embedding_files._prepare(root, 'recording', 4, rows)
    pack_path = root / embedding_files.relative('recording', first[0][2])
    assert pack_path.exists()
    os.utime(pack_path, (1000, 1000))

    calls = []
    real_write = fao.write
    monkeypatch.setattr(fao, 'write', lambda *a, **kw: (calls.append(a[0]), real_write(*a, **kw))[1])
    second = embedding_files._prepare(root, 'recording', 4, rows)
    assert second == first
    assert calls == []
    assert pack_path.stat().st_mtime > 1000


def test_empty_retry_skips_alternatives_file_and_conflicts_dedup_ignores_timestamp(file_backed_store):
    store = file_backed_store
    entry_id = store.tracks.upsert_track('vid1', 'Song', 'Artist', None, 180)
    key = store.tracks.identity_key_for_video('vid1')
    rec_id = store.tracks.recording_for_source('vid1')

    before_files = store.conn.execute(
        "SELECT COUNT(*) FROM collection_file_writes WHERE kind='runtime-metadata'"
    ).fetchone()[0]
    store.enrichment_state.record_enrichment_attempt(
        key, 'lastfm', {}, retry=True, now=1000.0, error='HTTP 503', retry_after=1060.0
    )
    after_files = store.conn.execute(
        "SELECT COUNT(*) FROM collection_file_writes WHERE kind='runtime-metadata'"
    ).fetchone()[0]
    assert after_files == before_files
    st = store.enrichment_state.enrichment_provider_state(rec_id, include_previous=True)['lastfm']
    assert st['status'] == 'retry'
    assert st['error'] == 'HTTP 503'

    # Conflict dedup ignores volatile `at` timestamp
    store.enrichment_state.record_enrichment_attempt(key, 'deezer', {'genre': 'House'}, now=1001.0)
    store.enrichment_state.record_enrichment_attempt(key, 'discogs', {'genre': 'Techno'}, now=1002.0)
    store.enrichment.upsert_conflict(
        entry_id, 'genre', [{'provider': 'deezer', 'value': 'House', 'at': 1001.0},
                            {'provider': 'discogs', 'value': 'Techno', 'at': 1002.0}], now=1003.0
    )
    conflict_count_1 = store.conn.execute(
        "SELECT COUNT(*) FROM collection_file_writes WHERE kind='runtime-metadata' AND owner_id->>0='conflicts'"
    ).fetchone()[0]
    # Re-upsert with newer timestamps but identical (provider, value) candidates -> no new file!
    store.enrichment.upsert_conflict(
        entry_id, 'genre', [{'provider': 'deezer', 'value': 'House', 'at': 2001.0},
                            {'provider': 'discogs', 'value': 'Techno', 'at': 2002.0}], now=2003.0
    )
    conflict_count_2 = store.conn.execute(
        "SELECT COUNT(*) FROM collection_file_writes WHERE kind='runtime-metadata' AND owner_id->>0='conflicts'"
    ).fetchone()[0]
    assert conflict_count_2 == conflict_count_1


def test_radio_checkpoint_digests_encoder_and_idle_save_ignores_now_sampled_at():
    big_encoder = '{"vocab": [' + ','.join(f'"t{i}"' for i in range(4000)) + ']}'
    candidates = SimpleNamespace(
        tuning={}, choice_context={}, group_allocation={}, now_posterior={'1': 0.5},
        now_sampled_at=1000.0, now_gain=0.2, encoding_model=big_encoder,
    )
    session = Session(candidates, 'On Air', phase=Phase.PLAYING)
    session.local_id = 42
    encoded = radio_persistence.encode(session)
    assert len(encoded) < 2000
    assert radio_persistence.encoder_digest(big_encoder) in encoded

    saves = []
    checkpoints = SimpleNamespace(
        load=lambda: (None, 0),
        save=lambda payload, expected=0: (saves.append(payload), expected + 1)[1],
    )
    persistence = radio_persistence.RadioPersistence(checkpoints)
    persistence.save(session)
    assert len(saves) == 1

    # Idle now_sampled_at bump should NOT trigger save_if_dirty()
    candidates.now_sampled_at = 1120.0
    persistence.save_if_dirty(session)
    assert len(saves) == 1

    # Explicit save() still persists now_sampled_at (preserving responsiveness contract)
    persistence.save(session)
    assert len(saves) == 2
    assert '"now_sampled_at": 1120.0' in saves[-1]


def test_file_collection_does_not_livelock_on_large_shard_for_non_connection_owner(tmp_path):
    root = tmp_path / 'store'
    shard = root / 'ab'
    shard.mkdir(parents=True)
    now = 10_000.0
    # 300 fresh (retained) files + 10 old (collectible) files in a single shard
    for i in range(300):
        p = shard / f'{i:064x}.bin'
        fao.write(p, b'fresh')
        os.utime(p, (now, now))
    old_paths = []
    for i in range(300, 310):
        p = shard / f'{i:064x}.bin'
        fao.write(p, b'stale')
        os.utime(p, (now - 3600, now - 3600))
        old_paths.append(p)

    class NonConnectionOwner:
        pass

    owner = NonConnectionOwner()
    found = set()
    for _ in range(12):
        state = {'more': False}
        with file_collection.collection(owner, root, name='.collect.json',
                                        valid_shard=file_paths.is_shard_dir) as work:
            for item in file_collection.step_cursor(
                work, 64,
                lambda p: p if p.stat().st_mtime <= now - 900 else None,
                state=state,
            ):
                found.add(item)
            work.save()
        if not state['more'] and len(found) == len(old_paths):
            break
    assert found == set(old_paths)


def test_retention_indexes_and_blocked_collector_preserves_cursor_and_pending(file_backed_store):
    store = file_backed_store
    # Verify C301 indexes are used by SQLite query planner
    plan_pending = ' '.join(
        r[3] for r in store.conn.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM collection_file_writes WHERE file_status='pending' AND id>0 ORDER BY id LIMIT 10"
        ).fetchall()
    )
    assert 'ix_collection_file_writes_pending' in plan_pending
    plan_emb = ' '.join(
        r[3] for r in store.conn.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM recording_embedding_files WHERE publication=? AND file_id IS NULL LIMIT 1",
            (b'0' * 32,),
        ).fetchall()
    )
    assert 'ix_recording_embedding_files_publication' in plan_emb

    # Verify blocked collector sets pending_collection=True (short retry, not 300s idle)
    with file_collection.retained_reader(store.embeddings.files.root):
        store.embeddings.collect(10_000.0)
        assert store.embeddings.pending_collection is True
    with file_collection.retained_reader(store.vibe_models.files.root):
        store.vibe_models.collect(10_000.0)
        assert store.vibe_models.pending_collection is True

    # Verify ManagedFileRetention._prune_dead_receipts sets pending=True when blocked on .readers.lock
    managed = store.retention.managed
    roots = {root.name.split('.')[-1]: root for root in managed.pending_roots}
    evidence_root = roots['evidence']
    rec_root = roots['recommendations']
    evidence_root.mkdir(parents=True, exist_ok=True)
    rec_root.mkdir(parents=True, exist_ok=True)
    with store.conn.atomic():
        store.conn.execute(
            "INSERT INTO collection_file_writes(kind, owner_id, content_digest, byte_size, file_status, selected) "
            "VALUES ('listening-evidence', json_array('artifact', 'ev-blocked'), ?, 8, 'ready', 0)",
            ('a' * 64,),
        )
    managed.pending = False
    with file_collection.retained_reader(evidence_root):
        managed._prune_dead_receipts(10_000.0)
        assert managed.pending is True
    with store.conn.atomic():
        store.conn.execute(
            "INSERT INTO collection_file_writes(kind, owner_id, content_digest, byte_size, file_status) "
            "VALUES ('recommendation-output', json_array(90011, 'prepared_outputs', 'home', '0'), ?, 9, 'ready')",
            ('b' * 64,),
        )
    managed.pending = False
    with file_collection.retained_reader(rec_root):
        managed._prune_dead_receipts(10_000.0)
        assert managed.pending is True
        assert managed._detached_rec_cursor == 0


def test_wal_journal_size_limit_and_truncate_checkpoint(file_backed_store):
    store = file_backed_store
    db_path = store._db_path
    limit = store.conn.execute('PRAGMA journal_size_limit').fetchone()[0]
    assert limit == sqlite_lifecycle.JOURNAL_SIZE_LIMIT_BYTES

    # Generate substantial WAL frames while a pinned reader blocks automatic truncation
    with store.read_snapshot() as snap:
        snap.store.conn.execute('SELECT 1 FROM settings LIMIT 1').fetchone()
        for i in range(60):
            with store.conn.atomic():
                store.conn.execute(
                    "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
                    (f'wal_test_{i}', 'x' * 4000),
                )
        wal_during = sqlite_lifecycle.wal_file_size(db_path)
        assert wal_during > 0
        # While pinned, bounded truncate checkpoint must not hang and reports pending when above threshold
        partial = sqlite_lifecycle.truncate_wal_checkpoint(store.conn, threshold_bytes=1, busy_timeout_ms=10)
        assert partial['busy'] == 1 or partial['wal_bytes'] > 0

    # Once the pinned reader exits, truncate_wal_checkpoint shrinks WAL to 0 bytes
    done = sqlite_lifecycle.truncate_wal_checkpoint(store.conn, threshold_bytes=1, busy_timeout_ms=50)
    assert done['busy'] == 0
    assert done['wal_bytes'] == 0
    assert done['pending'] is False
