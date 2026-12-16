"""Verify On Air launch tokens, seed references, mirror documents and TV continuations cutover."""
from contextlib import closing
from dataclasses import replace
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.core.test_repository_publication_guards_2249 import install_publication_predecessor
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, playback_state_cutover as change, regular
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import (
    playback_bindings,
    recommendation_output_records,
    track_sources,
    tv_continuations,
)


def test_populated_playback_cutover_rolls_back_then_preserves_state_and_restart(tmp_path, monkeypatch):
    path = tmp_path / 'playback.db'
    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])

    seed_ref = {
        'filename': 'rec/1.json',
        'content_digest': 'a' * 64,
        'byte_size': 123,
        'menu_id': 'seeds-menu',
        'comparison_run_id': None,
        'run_ref': None,
        'run_resolution': None,
        'seed_subjects': [{'position': 0, 'video_id': 'vid-1', 'entry_id': 1, 'recording_id': 1, 'resolution_reason': None}],
    }
    pending_bindings = [{
        'account_id': 1,
        'playlist_scope_id': '@playlist:app-1',
        'video_id': 'vid-1',
        'opportunity_id': 'opp-1',
        'option_id': 'opt-1',
        'bound_at': 100.0,
    }]
    baseline_clean = {
        'title': 'Clean Mirror',
        'local_revision': 'rev-clean',
        'confirmed_at': 50.0,
        'items': [{'local_id': 1, 'video_id': 'vid-1', 'handle': 'h-1'}],
    }
    baseline_dirty = {
        'title': 'Dirty Mirror',
        'local_revision': 'rev-old',
        'confirmed_at': 40.0,
        'items': [],
    }
    attempt_doc = {'kind': 'update', 'marker': 'mk-1', 'local_revision': 'rev-dirty', 'started_at': 60.0}
    tv_bound = [{
        'id': 1, 'request_key': '1:tok:req1', 'source_playlist_id': 1, 'source_ref': 1,
        'source_resolution': None, 'input_stream': 'tok', 'request_id': 'req1',
        'target_stream': 'tok2', 'created_at': None, 'status': 'complete',
        'target_playlist_id': 1, 'target_ref': 1, 'target_resolution': None,
        'built_at': 70.0, 'items': [],
    }]
    tv_unresolved = [{
        'id': 2, 'request_key': '999:tok:req2', 'source_playlist_id': 999, 'source_ref': None,
        'source_resolution': 'missing_playlist', 'input_stream': 'tok', 'request_id': 'req2',
        'target_stream': 'tok3', 'created_at': None, 'status': 'complete',
        'target_playlist_id': 999, 'target_ref': None, 'target_resolution': 'missing_playlist',
        'built_at': 80.0, 'items': [],
    }]

    with closing(store.conn) as conn:
        install_publication_predecessor(store, boundary)
        with conn.atomic():
            account = conn.execute("INSERT INTO accounts(label,active,is_master) VALUES ('main',1,1)").lastrowid
            rid = conn.execute("INSERT INTO recordings(identity_key) VALUES ('rec-1')").lastrowid
            conn.execute(
                "INSERT INTO track_sources(recording_id,video_id,source_type) VALUES (?,'vid-1','youtube')",
                (rid,),
            )
            conn.execute(
                "INSERT INTO playlist_scopes(id,provider_playlist_id,kind) VALUES ('@playlist:app-1','PL_CLEAN','app')"
            )
            conn.execute(
                "INSERT INTO playlist_scopes(id,provider_playlist_id,kind) VALUES ('@playlist:app-2','PL_DIRTY','app')"
            )
            p_clean = conn.execute(
                "INSERT INTO playlists(account_id,title,track_count,content_hash,local_revision,playlist_scope_id,"
                "is_current,mirror_baseline,tv_continuations) VALUES (?,'Clean Mirror',1,'rev-clean','rev-clean',"
                "'@playlist:app-1',1,?,?)",
                (account, json.dumps(baseline_clean), json.dumps(tv_bound)),
            ).lastrowid
            p_dirty = conn.execute(
                "INSERT INTO playlists(account_id,title,track_count,content_hash,local_revision,playlist_scope_id,"
                "is_current,mirror_baseline,mirror_attempt) VALUES (?,'Dirty Mirror',0,'rev-dirty','rev-dirty',"
                "'@playlist:app-2',1,?,?)",
                (account, json.dumps(baseline_dirty), json.dumps(attempt_doc)),
            ).lastrowid
            conn.execute(
                "INSERT INTO radio_sessions(id,status,launch_ids) VALUES ('ep-1','reserved','[\"launch-alpha\"]')"
            )
            conn.execute(
                "INSERT INTO radio_sessions(id,status,first_sounds_active) VALUES ('ep-fs','reserved',1)"
            )
            conn.execute("INSERT INTO settings(key,value) VALUES ('radio_seed_reference',?)", (json.dumps(seed_ref),))
            conn.execute("INSERT INTO settings(key,value) VALUES ('choice_playback_pending',?)",
                         (json.dumps(pending_bindings),))
            conn.execute("INSERT INTO settings(key,value) VALUES ('tv_unresolved_continuations',?)",
                         (json.dumps(tv_unresolved),))

        triggers_before = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))

        migration = regular.CHANGES[boundary]

        def interrupted(connection, context):
            migration.apply(connection, context)
            raise RuntimeError('interrupted playback cutover')

        with monkeypatch.context() as patch:
            patch.setattr(regular, 'CHANGES', (*regular.CHANGES[:boundary], replace(migration, apply=interrupted)))
            with pytest.raises(RuntimeError, match='interrupted playback cutover'):
                migrate(conn)

        assert conn.execute("SELECT launch_ids FROM radio_sessions WHERE id='ep-1'").fetchone()[0] == '["launch-alpha"]'
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == history

        store.init_schema()
        store._bind_repositories()

        assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == triggers_before - 4
        assert store.radio_checkpoints.launch_receipts() == {'launch-alpha': 'ep-1'}
        assert not store.radio_checkpoints.reserve_launch('launch-alpha', 'ep-2')
        assert store.radio_checkpoints.reserve_launch('launch-beta', 'ep-2')
        assert store.radio_checkpoints.launch_receipts() == {'launch-alpha': 'ep-1', 'launch-beta': 'ep-2'}

        assert recommendation_output_records.saved_reference(conn, recommendation_output_records.RADIO_SEED_OWNER) == seed_ref
        assert playback_bindings.pending(conn) == pending_bindings
        assert store.youtube.mirror_state(p_clean)['mirror_baseline'] == baseline_clean
        assert store.youtube.mirror_state(p_clean)['mirror_attempt'] is None
        assert store.youtube.mirror_state(p_dirty)['mirror_baseline'] == baseline_dirty
        assert store.youtube.mirror_state(p_dirty)['mirror_attempt'] == attempt_doc
        assert store.youtube.mirror_batch(dirty_only=True) == [p_dirty]
        assert [row['id'] for row in tv_continuations.read_all(conn)] == [1, 2]
        assert tv_continuations.header(conn, '1:tok:req1', p_clean)['id'] == 1
        assert tv_continuations.header(conn, '999:tok:req2', 999)['id'] == 2
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()

    with closing(Store.open_current(path).conn) as conn:
        assert dict(conn.execute('SELECT launch_id,id FROM radio_sessions WHERE launch_id IS NOT NULL')) == {
            'launch-alpha': 'ep-1', 'launch-beta': 'ep-2',
        }
        assert [row['id'] for row in tv_continuations.read_all(conn)] == [1, 2]


def test_invalid_stored_launch_tokens_fail_closed(tmp_path):
    store = Store(tmp_path / 'invalid-launch.db')
    with closing(store.conn) as conn:
        boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
        install_publication_predecessor(store, boundary)
        with conn.atomic():
            conn.execute("INSERT INTO radio_sessions(id,status,launch_ids) VALUES ('ep-a','reserved','[\"a\",\"b\"]')")
        with pytest.raises(MigrationError, match='Invalid stored Radio launch tokens'):
            migrate(conn)
        assert 'launch_ids' in {row[1] for row in conn.execute('PRAGMA table_info(radio_sessions)')}
        assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == boundary


def test_repository_enforces_radio_seed_entry_retention_without_triggers(file_backed_store):
    store = file_backed_store
    with store.conn.atomic():
        rid = store.conn.execute("INSERT INTO recordings(identity_key) VALUES ('seed-rec')").lastrowid
        entry = store.conn.execute(
            "INSERT INTO track_sources(recording_id,video_id,source_type) VALUES (?,'seed-vid','youtube')",
            (rid,),
        ).lastrowid
    offer = {'menu_id': 'seeds', 'tracks': [{'video_id': 'seed-vid', 'recording_id': rid, 'key': 'seed-rec'}]}
    store.settings.set_setting('radio_seed_offer', json.dumps(offer))
    assert not store.conn.execute(
        "SELECT 1 FROM settings WHERE key IN ('radio_seed_offer','radio_seed_reference')"
    ).fetchone()

    with pytest.raises(sqlite3.IntegrityError, match='A saved Radio seed retains this entry'), store.conn.atomic():
        track_sources.delete(store.conn, entry)

    store.settings.delete_setting('radio_seed_offer')
    with store.conn.atomic():
        assert track_sources.delete(store.conn, entry) is True
