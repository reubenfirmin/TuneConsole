"""Focused verification for schema trigger consolidation, view optimization, and dead-column drops."""
from contextlib import closing
import sqlite3

import pytest

from tests.audio_model_support import save_measured_vibe
from tests.genre_catalog_support import bound_catalog
from yt_playlist.core.migrations import (
    catalog_metadata_storage_cutover,
    consolidate_schema_triggers,
    drop_dead_schema_columns,
    migrate,
    optimize_schema_views,
    regular,
    schema_bootstrap,
    remove_recovery_operation_triggers,
    remove_recovery_reference_triggers,
    remove_catalog_refresh_triggers,
    remove_domain_integrity_guards,
    remove_remaining_schema_triggers,
)
from yt_playlist.composition.store import Store
from yt_playlist.repos import album_catalog as albums
from yt_playlist.repos import catalog_keys, collection_file_writes, content_work, genre_classifications, metadata_runtime
from yt_playlist.repos import collection_recovery_epoch as recovery_epoch
from yt_playlist.repos import undo_retention
from yt_playlist.repos import sync_state, track_sources


def test_consolidated_triggers_preserve_revisions_recovery_and_abort_messages(store):
    conn = store.conn
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    assert present == set()
    assert not (set(remove_remaining_schema_triggers.NAMES) & present)

    # 1. Source repository updates enqueue content work once per subject.
    entry = store.tracks.upsert_track('vid1', 'Song', 'Artist', None, 180)
    key = store.tracks.identity_key_for_video('vid1')
    with conn:
        refresh_before = int(store.settings.get_setting('recommendation_refresh_revision') or '0')
        serial = "SELECT seq FROM sqlite_sequence WHERE name='content_refresh_queue'"
        pending_before = conn.execute(serial).fetchone()[0]
        track_sources.write_field(conn, entry, 'title', 'Renamed Song')
    assert int(store.settings.get_setting('recommendation_refresh_revision')) == refresh_before + 1
    assert conn.execute(serial).fetchone()[0] == pending_before + 1
    assert conn.execute('SELECT count(*) FROM content_refreshes WHERE identity_key=?', (key,)).fetchone()[0] == 1

    # 2. The feedback repository requests one refresh after its complete write.
    refresh_before = int(store.settings.get_setting('recommendation_refresh_revision') or '0')
    store.rec_model.record_feedback('home', key, 'dismiss', now=10.)
    assert int(store.settings.get_setting('recommendation_refresh_revision')) == refresh_before + 1
    assert store.settings.get_setting('recommendation_evidence_revision') is None

    # 3. Repository settings guards preserve every exact abort message
    cases = (
        ('radio_current_session', 'Collection state requires its domain owner'),
        ('playlist_gc_retry:abc', 'Workflow settings require their explicit owner'),
        ('radio_seed_offer', 'Saved recommendation output requires its domain owner'),
        ('spotify_library_import_job', 'Spotify import state requires its job owner'),
        ('taste_settings_checkpoint_v1', 'Taste controls require their domain owner'),
    )
    for bad_key, message in cases:
        with pytest.raises(sqlite3.IntegrityError, match=message):
            store.settings.repository.set_setting(bad_key, '{}')

    # 4. Repository collection_file_writes guards preserve every exact abort message without triggers
    digest = '0' * 64
    with pytest.raises(sqlite3.IntegrityError, match='Invalid file receipt owner or size'), conn:
        collection_file_writes.reserve(conn, 'profile', 'bad', (digest, 1))
    with pytest.raises(sqlite3.IntegrityError, match='Invalid recommendation file receipt'), conn:
        collection_file_writes.reserve(conn, 'recommendation-output', 'not-json', (digest, 1))
    with pytest.raises(sqlite3.IntegrityError, match='Invalid shared Vibe model file identity'), conn:
        collection_file_writes.reserve(conn, 'vibe-model', 'abc', (digest, 1))

    # 4b. Content refresh queue updates directly via owning repository paths with zero triggers
    with conn:
        metadata_runtime.select(conn, entry, 'bpm', 128, 'musicbrainz', now=11.)
        genre_classifications.write(conn, 'recordings', store.tracks.catalog_subject(entry)['recording_id'], 'House')
        orphan_rec = conn.execute(
            "INSERT INTO recordings(identity_key,title,artist) VALUES ('orphan|key','Orphan','Artist')"
        ).lastrowid
        catalog_keys.delete_recording(conn, orphan_rec)
    assert conn.execute("SELECT count(*) FROM content_refreshes WHERE identity_key='orphan|key'").fetchone()[0] == 1

    # 5. Recovery owners publish reference changes; unrelated settings stay quiet.
    rev0 = recovery_epoch.revision(conn)
    with conn:
        conn.execute("INSERT INTO settings(key,value) VALUES ('plain-setting','1')")
        conn.execute("UPDATE settings SET value='2' WHERE key='plain-setting'")
    assert recovery_epoch.revision(conn) == rev0
    with conn.atomic():
        sync_state.save_head(conn, {'recovery_filename': 'sync-a.json'})
    assert recovery_epoch.revision(conn) == rev0 + 1
    with conn.atomic():
        sync_state.save_head(conn, {'recovery_filename': 'sync-b.json'})
    assert recovery_epoch.revision(conn) == rev0 + 2
    with conn.atomic():
        from yt_playlist.repos import worker_documents
        worker_documents.put(conn, {'library_sync_attempt': None})
    assert recovery_epoch.revision(conn) == rev0 + 3


def test_optimized_views_and_query_plans_push_down_predicates(store):
    conn = store.conn
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
    assert (set(optimize_schema_views.INDEXES) - set(catalog_metadata_storage_cutover.DROPPED_INDEXES)) <= indexes

    # album_tracks by entry_id uses ix_album_occurrence_entry instead of scanning album_track_occurrences
    plan = ' '.join(row[3] for row in conn.execute('EXPLAIN QUERY PLAN SELECT * FROM album_tracks WHERE entry_id=1'))
    assert 'ix_album_occurrence_entry' in plan
    assert 'ix_album_item_album' in indexes

    # served_vibe_fits pushes recording_id IN (...) into both branches (no ROW_NUMBER materialization)
    vibe_plan = ' '.join(
        row[3] for row in conn.execute("EXPLAIN QUERY PLAN SELECT * FROM served_vibe_fits WHERE recording_id IN (1,2) AND vibe='relax'")
    )
    assert 'SEARCH recording_vibes USING PRIMARY KEY (recording_id=? AND vibe=?)' in vibe_plan
    assert 'SEARCH l USING INDEX ix_musical_links_acousticbrainz_classifiers (recording_id=?)' in vibe_plan

    # fit_scores and ranking_fits push down requested IDs and return accurate values
    store.tracks.upsert_track('v1', 'Track One', 'Artist One')
    rid = store.tracks.recording_for_source('v1')
    key = store.tracks.identity_key_for_video('v1')
    with conn:
        save_measured_vibe(conn, rid, 'relax', 0.77)
    assert store.vibe_predictions.fit_scores([key], 'relax') == {key: pytest.approx(0.77)}
    ranking = store.vibe_predictions.ranking_fits([key], 'relax')
    assert ranking[key]['score'] == pytest.approx(0.77)
    assert ranking[key]['source'] == 'audio_measurement'

    # discovered_albums handles unshown candidate albums as offered_count=0 and prunable_album_rows matches
    with conn:
        album_id = albums.observe(conn, 'MPREb_test_empty', artist='Artist', title='Album')
        conn.execute('UPDATE albums SET discovery_found_at=100 WHERE id=?', (album_id,))
    row = conn.execute("SELECT browse_id,offered_count,first_shown,last_shown FROM discovered_albums WHERE browse_id='MPREb_test_empty'").fetchone()
    assert tuple(row) == ('MPREb_test_empty', 0, None, None)
    assert store.discovery.repository.prunable_album_rows() == [
        {'browse_id': 'MPREb_test_empty', 'album_id': album_id}
    ]


def test_dead_columns_dropped_and_dependent_paths_work(store):
    conn = store.conn
    for table, cols in drop_dead_schema_columns.DROPPED_COLUMNS.items():
        present = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
        assert not (set(cols) & present), (table, set(cols) & present)

    # Historical joint-head data remains writable after its unused hook retires.
    before = conn.execute('SELECT accuracy_revision FROM rec_vibe_pending WHERE position=0').fetchone()[0]
    with conn:
        conn.execute("UPDATE vibe_definitions SET joint_head=? WHERE vibe='relax'", ('a' * 64,))
    after = conn.execute('SELECT accuracy_revision FROM rec_vibe_pending WHERE position=0').fetchone()[0]
    assert after == before
    assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='vibe_accuracy_head'").fetchone()

    # album_feedback.account_id remains nullable for legacy unknown-author rows
    with conn:
        album_id = albums.observe(conn, 'MPREb_legacy_fb')
        conn.execute(
            "INSERT INTO album_feedback(album_id,source_browse_id,response,created_at) VALUES (?,'MPREb_legacy_fb','more',1)",
            (album_id,),
        )
    assert conn.execute('SELECT account_id FROM album_feedback WHERE album_id=?', (album_id,)).fetchone()[0] is None

    # undo_retention.prune_expired_actions works cleanly without actions.parent_action_id
    with conn:
        deleted, has_more = undo_retention.prune_expired_actions(conn, now=1_000_000)
    assert deleted == [] and has_more is False


def test_upgrade_from_c292_to_c295_preserves_data_and_validates(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'upgrade292.db')
    with closing(store.conn) as conn:
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', regular.CHANGES[:292])
            migrate(conn)
        before_triggers = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        with monkeypatch.context() as target:
            target.setattr(regular, 'CHANGES', regular.CHANGES[:295])
            migrate(conn)
        after_triggers = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        assert before_triggers - after_triggers == 69
        migrate(conn)
        assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == regular.CHANGES[-1].version
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        # Re-open validation passes cleanly
        migrate(conn)
