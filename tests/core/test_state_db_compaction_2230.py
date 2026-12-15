"""Focused regression tests for #2230 (metadata_provider_history, recording_relationships, auto_vacuum)."""
from contextlib import closing
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.core.migrations import compact_metadata_and_relationship_history, migrate, regular, schema_bootstrap
from yt_playlist.composition.store import Store
from yt_playlist.repos import metadata_history, metadata_writes as metadata, recording_relationships


def test_2230_metadata_provider_history_keeps_latest_per_entry_field_and_skips_noop(store):
    entry = store.tracks.upsert_track('vid1', 'Automata', 'Artist', 'Ex Machina', 216)
    recording = store.tracks.catalog_subject(entry)['recording_id']

    # Routine select without repair evidence updates field_metadata_selections without logging select history.
    with store.conn:
        metadata.select(store.conn, entry, 'album', 'Ex Machina', 'youtube', now=100)
    assert metadata_history.event_tuples(store.conn, recording, operation='select') == []

    with store.conn:
        metadata_history.append(store.conn, entry, recording, 'album', 'youtube', 'select', 'Ex Machina', 100)
    first_events = metadata_history.event_tuples(store.conn, recording, operation='select')
    album_events = [e for e in first_events if e[1] == entry and e[2] == 'album']
    assert len(album_events) == 1
    first_id = album_events[0][0]

    # Repeated identical appends must be a pure no-op (no duplicate events, no id bump).
    for step in range(1, 20):
        with store.conn:
            metadata_history.append(store.conn, entry, recording, 'album', 'youtube', 'select', 'Ex Machina', 100 + step)
    after_repeats = metadata_history.event_tuples(store.conn, recording, operation='select')
    album_events = [e for e in after_repeats if e[1] == entry and e[2] == 'album']
    assert len(album_events) == 1
    assert album_events[0][0] == first_id

    # A changed value replaces the prior (entry, field) select event instead of growing unboundedly.
    with store.conn:
        metadata_history.append(store.conn, entry, recording, 'album', 'youtube', 'select', 'Ex Machina (Deluxe)', 200)
    after_change = metadata_history.event_tuples(store.conn, recording, operation='select')
    album_events = [e for e in after_change if e[1] == entry and e[2] == 'album']
    assert len(album_events) == 1
    assert album_events[0][5] == 'Ex Machina (Deluxe)'
    assert album_events[0][7] == 200


def test_2230_compact_provider_history_trims_legacy_duplicates_preserving_corrections(store):
    entry = store.tracks.upsert_track('vid2', 'Song', 'Artist', 'Album', 200)
    recording = store.tracks.catalog_subject(entry)['recording_id']

    # Seed legacy duplicated select rows and a user correction.
    legacy = [
        (101, recording, entry, 'album', 'youtube', 'select', 'Old Album', None, 10),
        (102, recording, entry, 'album', 'youtube', 'select', 'Old Album', None, 20),
        (103, recording, entry, 'album', 'youtube', 'select', 'Latest Album', None, 30),
        (104, recording, entry, 'duration_s', 'youtube', 'select', None, 200, 10),
        (105, recording, entry, 'duration_s', 'youtube', 'select', None, 200, 30),
    ]
    with store.conn:
        store.conn.execute("DELETE FROM recording_metadata_events WHERE recording_id=? AND operation='select'",
                           (recording,))
        store.conn.executemany(
            'INSERT INTO recording_metadata_events('
            'id,recording_id,entry_id,field,source,operation,text_value,number_value,changed_at'
            ') VALUES (?,?,?,?,?,?,?,?,?)',
            legacy,
        )
        metadata_history.append(store.conn, entry, recording, 'album', 'user', 'edit', 'Manual Album', 40)

    with store.conn:
        rows_updated, events_removed = metadata_history.compact_provider_history(store.conn)
    assert rows_updated == 1
    assert events_removed == 3

    compacted = metadata_history.event_tuples(store.conn, recording, operation='select')
    assert [(e[0], e[2], e[5]) for e in compacted] == [(103, 'album', 'Latest Album'), (105, 'duration_s', 200)]

    corrections = metadata_history.corrections(store.conn, recording)
    assert len(corrections) == 1 and corrections[0][5] == 'Manual Album'


def test_2230_prune_superseded_youtube_version_groups_preserves_user_undo_and_musicbrainz(store):
    e1 = store.tracks.upsert_track('yt1', 'Song', 'Artist', 'Album 1', 200)
    e2 = store.tracks.upsert_track('yt2', 'Song (Mix)', 'Artist', 'Album 2', 210)
    rec1 = store.tracks.catalog_subject(e1)['recording_id']
    rec2 = store.tracks.catalog_subject(e2)['recording_id']
    group_id = 'youtube-song-version:test-group'

    with store.conn:
        # Build a 4-revision youtube_album_track chain on rec1, then a user split on top.
        r1 = store.conn.execute('''
            INSERT INTO recording_relationships(recording_id,kind,version_group_id,status,source,observed_at,change_id,previous_id)
            VALUES (?,'version_group',?,'accepted','youtube_album_track',10,'c1',NULL)
        ''', (rec1, group_id)).lastrowid
        r2 = store.conn.execute('''
            INSERT INTO recording_relationships(recording_id,kind,version_group_id,status,source,observed_at,change_id,previous_id)
            VALUES (?,'version_group',?,'accepted','youtube_album_track',20,'c2',?)
        ''', (rec1, group_id, r1)).lastrowid
        r3 = store.conn.execute('''
            INSERT INTO recording_relationships(recording_id,kind,version_group_id,status,source,observed_at,change_id,previous_id)
            VALUES (?,'version_group',?,'accepted','youtube_album_track',30,'c3',?)
        ''', (rec1, group_id, r2)).lastrowid
        u4 = store.conn.execute('''
            INSERT INTO recording_relationships(recording_id,kind,version_group_id,status,source,observed_at,change_id,previous_id)
            VALUES (?,'version_group',?,'withdrawn','user',40,'user-batch',?)
        ''', (rec1, group_id, r3)).lastrowid
        for rid, ev in ((r1, {'rev': 1}), (r2, {'rev': 2}), (r3, {'rev': 3}), (u4, {'decision': 'split'})):
            recording_relationships._store_relationship_evidence(store.conn, rec1, rid, ev)

        # Build a 3-revision pure youtube_album_track chain on rec2 (no user edit).
        b1 = store.conn.execute('''
            INSERT INTO recording_relationships(recording_id,kind,version_group_id,status,source,observed_at,change_id,previous_id)
            VALUES (?,'version_group',?,'accepted','youtube_album_track',10,'b1',NULL)
        ''', (rec2, group_id)).lastrowid
        b2 = store.conn.execute('''
            INSERT INTO recording_relationships(recording_id,kind,version_group_id,status,source,observed_at,change_id,previous_id)
            VALUES (?,'version_group',?,'accepted','youtube_album_track',20,'b2',?)
        ''', (rec2, group_id, b1)).lastrowid
        b3 = store.conn.execute('''
            INSERT INTO recording_relationships(recording_id,kind,version_group_id,status,source,observed_at,change_id,previous_id)
            VALUES (?,'version_group',?,'accepted','youtube_album_track',30,'b3',?)
        ''', (rec2, group_id, b2)).lastrowid

        # Build a 2-revision musicbrainz version_group chain on rec2 — must stay untouched.
        m1 = store.conn.execute('''
            INSERT INTO recording_relationships(recording_id,kind,version_group_id,status,source,observed_at,change_id,previous_id)
            VALUES (?,'version_group','mb:group','accepted','musicbrainz',10,'m1',NULL)
        ''', (rec2,)).lastrowid
        m2 = store.conn.execute('''
            INSERT INTO recording_relationships(recording_id,kind,version_group_id,status,source,observed_at,change_id,previous_id)
            VALUES (?,'version_group','mb:group','withdrawn','musicbrainz',20,'m2',?)
        ''', (rec2, m1)).lastrowid
        for rid, ev in ((b1, {'rev': 1}), (b2, {'rev': 2}), (b3, {'rev': 3}), (m1, {'mb': 1}), (m2, {'mb': 2})):
            recording_relationships._store_relationship_evidence(store.conn, rec2, rid, ev)

        removed = recording_relationships.prune_superseded_youtube_version_groups(store.conn)

    assert removed == 4  # r1, r2, b1, b2 removed; r3 kept for user undo, b3 kept as head, m1/m2 untouched
    remaining = {
        row['id']: (row['previous_id'], row['source'], row['status'])
        for row in store.conn.execute('SELECT id,previous_id,source,status FROM recording_relationships')
    }
    assert set(remaining) == {r3, u4, b3, m1, m2}
    assert remaining[r3][0] is None
    assert remaining[u4][0] == r3
    assert remaining[b3][0] is None
    assert remaining[m2][0] == m1
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()

    # User undo of u4 still works cleanly because r3 was preserved!
    with store.conn:
        recording_relationships.undo(store.conn, rec1, 'user-batch', now=50)
    head_status = store.conn.execute(f'''
        SELECT status FROM recording_relationships l
        WHERE l.recording_id=? AND l.version_group_id=? AND {recording_relationships.CURRENT}
    ''', (rec1, group_id)).fetchone()[0]
    assert head_status == 'accepted'


def test_2230_fresh_and_upgraded_dbs_enable_incremental_auto_vacuum_and_reclaim_pages(tmp_path):
    # 1. Brand-new database gets auto_vacuum=INCREMENTAL immediately without needing VACUUM.
    fresh_path = tmp_path / 'fresh.db'
    fresh = Store(fresh_path)
    try:
        fresh.init_schema()
        assert fresh.conn.execute('PRAGMA auto_vacuum').fetchone()[0] == 2
        # Populate and delete a noticeable payload so pages enter the freelist, then reclaim incrementally.
        with fresh.conn:
            for index in range(60):
                fresh.conn.execute(
                    'INSERT INTO recordings(identity_key,title,artist) VALUES (?,?,?)',
                    (f'k-{index}', f'Song {index} ' + ('X' * 4000), 'Artist'))
            fresh.conn.execute("DELETE FROM recordings WHERE identity_key LIKE 'k-%'")
        fresh.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        freelist_before = fresh.conn.execute('PRAGMA freelist_count').fetchone()[0]
        pages_before = fresh.conn.execute('PRAGMA page_count').fetchone()[0]
        assert freelist_before >= 24
        size_before = fresh_path.stat().st_size

        # A single call must reclaim the full requested batch (8 pages), not just 1 page.
        first_step = fresh.retention.reclaim_database_pages(pages=8)
        assert first_step['reclaimed'] == 8
        assert first_step['pending'] is True

        # Also verify WorkerCoordinator (@finalizer) drains a full 8-page batch in a single call.
        from yt_playlist.core.activity import Activity
        activity = Activity()
        activity.coordinator.writer = fresh
        coord_step = activity.start_worker(fresh.retention.reclaim_database_pages, kwargs={'pages': 8}).result(5)
        assert coord_step['reclaimed'] == 8

        total_reclaimed = first_step['reclaimed'] + coord_step['reclaimed']
        for _ in range(20):
            result = fresh.retention.reclaim_database_pages(pages=8)
            total_reclaimed += result['reclaimed']
            if not result['pending']:
                break
        assert total_reclaimed >= 24
        assert fresh.conn.execute('PRAGMA freelist_count').fetchone()[0] < freelist_before
        assert fresh.conn.execute('PRAGMA page_count').fetchone()[0] < pages_before
        fresh.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        assert fresh_path.stat().st_size < size_before
    finally:
        fresh.conn.close()

    # 2. Legacy database with auto_vacuum=0 switches to INCREMENTAL + compacts on upgrade (Change 289).
    legacy_path = tmp_path / 'legacy.db'
    legacy = Store(legacy_path)
    with closing(legacy.conn) as conn:
        assert conn.execute('PRAGMA auto_vacuum').fetchone()[0] == 0
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.0)
        original_changes = regular.CHANGES
        try:
            regular.CHANGES = original_changes[:288]
            migrate(conn, clock=lambda: 1.0)
        finally:
            regular.CHANGES = original_changes
        assert conn.execute('PRAGMA auto_vacuum').fetchone()[0] == 0
        assert conn.execute('SELECT MAX(version) FROM schema_changes').fetchone()[0] == 288

        # Seed bloated history before upgrading through Change 289.
        with conn.atomic():
            rec_id = conn.execute(
                "INSERT INTO recordings(identity_key,title,artist,metadata_provider_history) VALUES ('legacy|a','S','A',?)",
                (json.dumps([[i, 1, 'album', 'youtube', 'select', 'Same', None, i] for i in range(1, 51)]),)
            ).lastrowid

        legacy.init_schema()
        assert conn.execute('PRAGMA auto_vacuum').fetchone()[0] == 2
        assert conn.execute('SELECT MAX(version) FROM schema_changes').fetchone()[0] == len(regular.CHANGES)
        assert conn.execute('SELECT name FROM schema_changes WHERE version=289').fetchone()[0] == (
            compact_metadata_and_relationship_history.NAME)
        # Routine unproven select rows from legacy migrations are now pruned by #2624/#2627.
        compacted = conn.execute(
            "SELECT id FROM recording_metadata_events WHERE recording_id=? AND operation='select'",
            (rec_id,)).fetchall()
        assert compacted == []
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
