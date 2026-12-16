"""Schema hygiene: no JSON or internal runtime state stored in SQLite settings (#2308)."""
from contextlib import closing
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.genre_catalog_support import bound_catalog
from yt_playlist.composition.store import Store
from yt_playlist.core import rec_model_policy
from yt_playlist.core.migrations import current, migrate, regular, schema_bootstrap
from yt_playlist.core.migrations import retire_settings_json_and_runtime_state as upgrade
from yt_playlist.library import local_filename_formats
from yt_playlist.repos import (
    experiment_decision_state,
    graph_gap,
    playlist_recipe_state,
    rating_actions,
    recording_versions,
    recording_work_references,
    runtime_metadata_choices,
    sync_state,
    worker_settings,
)
from yt_playlist.repos.state_document_files import HOME, LOCAL, OWNERS, PLAYBACK, PREPARATION, REDIRECTS, SYNC, TASTE, WORKERS


def test_fresh_bootstrap_has_empty_settings_and_no_document_files(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path / 'home'))
    store = Store(tmp_path / 'fresh.db')
    with closing(store.conn) as conn:
        store.init_schema()
        assert dict(conn.execute('SELECT key, value FROM settings')) == {}
        assert conn.execute('SELECT count(*) FROM collection_file_writes WHERE id>0').fetchone()[0] == 0
        assert tuple(conn.execute(
            'SELECT refresh_revision, refresh_acknowledged FROM rec_vibe_pending WHERE position=0'
        ).fetchone()) == (1, 0)
        assert not (tmp_path / 'home').exists()


def test_populated_c382_upgrade_migrates_data_backfills_recordings_and_cleans_settings(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path / 'home'))
    boundary = next(i for i, change in enumerate(regular.CHANGES) if change.name == upgrade.NAME)
    db_path = tmp_path / 'pre_382.db'
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN')
            schema_bootstrap.install_release(conn, 1.)
        with pytest.MonkeyPatch.context() as pre:
            pre.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, clock=lambda: 1.)

        decisions = [{
            'decision': 'retire',
            'cohort': 'cohort-a',
            'reason': 'Keep decision history intact across C382',
            'at': 120.0,
            'powered': False,
            'basis': 'test basis',
            'live_evidence': {'ppr': None, 'cosine': None},
        }]
        session_weights = {
            'genre:rock': {'value': 1.5, 'at': 200.0, 'session': [1, 100.0]},
        }
        formats = [
            {'pattern': '{artist} - {title}', 'enabled': True},
            {'pattern': '{title}', 'enabled': False},
        ]
        legacy_settings = {
            'experiment_decision_history': json.dumps(decisions),
            'taste_session_weights_v1': json.dumps(session_weights),
            'local_filename_formats': json.dumps(formats),
            'last_plays_sync_at': '301.5',
            'verified_imports_repaired': 'fp-abc',
            'takeout_imported_at': '302.5',
            'spotify_imported_at': '303.5',
            'spotify_library_imported_at': '304.5',
            'home_mix_vibe': 'relax',
            'home_mix_tuning_updated_at': '401.0',
            'home_mix_vibe_updated_at': '402.0',
            'home_revisit_cursor': '5',
            'artist_start_music_draft': '1',
            'radio_used_seed_menu': 'menu-9',
            'rec_selection_paused': '1',
            'bridge_paired': '1',
            'enrich_active_run_id': 'run-xyz',
            'enrich_caught_up_at': '500.0',
            'graph_initial_sweep_complete': '1',
            'content_fit_version': 'v9',
            'recording_relationship_revision': '7',
            'recommendation_refresh_revision': '19',
            'recommendation_refresh_acknowledged': '12',
            'recording_mix_selection_ready': '0',
            'group_input_serial': '42',
            'playlist_recipe_id_high_water': '3',
            'playlist_canvas_id_high_water': '4',
            'metadata_choice_id_high_water': '8',
            'metadata_history_high_water': '9',
            'confirmed_rating_action_id_high_water': '11',
            'auto_sync_plays': '1',
            'bridge_token': 'old-token',
            'discovery:album_cursor': 'cursor-1',
            'discovery:scanned:@artist:42': '1',
            'home_stance': 'neutral',
            'radio_active': '1',
            'rec_content_cov_bucket': 'low',
            'repair_phantom_takeout_seen': '1',
            'trend_spotlight_last_shown_at': '99.0',
            'trend_spotlight_last_signature': 'sig-1',
            # Keep ordinary Setup / Taste / UI preference rows intact
            'lastfm_api_key': 'secret-lastfm',
            'rec_param:breadth_bias': '0.35',
            'home_last_panel': 'discovery',
            'onboard_dismissed': '1',
        }
        with conn:
            conn.executemany(
                'INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)',
                legacy_settings.items(),
            )
            rid = conn.execute(
                "INSERT INTO recordings(identity_key, title, artist, effective_duration_s, has_playable_source) "
                "VALUES ('song|artist', 'Song', 'Artist', NULL, 0)"
            ).lastrowid
            conn.execute(
                "INSERT INTO track_sources(recording_id, video_id, title, artist, effective_duration_s, "
                "source_type, available, effective_available) VALUES (?, 'vid-c382', 'Song', 'Artist', 240, 'youtube', 1, 1)",
                (rid,),
            )

        migrate(conn, clock=lambda: 2.)
        migrate(conn, clock=lambda: 2.)
        current.validate(conn)

        remaining_settings = dict(conn.execute('SELECT key, value FROM settings'))
        assert remaining_settings == {
            'lastfm_api_key': 'secret-lastfm',
            'rec_param:breadth_bias': '0.35',
            'home_last_panel': 'discovery',
            'onboard_dismissed': '1',
        }
        assert experiment_decision_state.records(conn) == decisions
        assert json.loads(worker_settings.read(conn, rec_model_policy.SESSION_WEIGHTS)) == session_weights
        assert LOCAL.read(conn, 'local_filename_formats') == formats
        assert recording_versions.revision(conn) == '7'
        assert tuple(conn.execute(
            'SELECT refresh_revision, refresh_acknowledged FROM rec_vibe_pending WHERE position=0'
        ).fetchone()) == (19, 12)
        assert tuple(conn.execute(
            'SELECT effective_duration_s, has_playable_source FROM recordings WHERE id=?', (rid,)
        ).fetchone()) == (240, 1)

        assert WORKERS.read(conn, 'graph_initial_sweep_complete') == '1'
        assert WORKERS.read(conn, 'enrich_active_run_id') == 'run-xyz'
        assert WORKERS.read(conn, 'enrich_caught_up_at') == '500.0'
        assert HOME.read(conn, 'home_mix_vibe') == 'relax'
        assert HOME.read(conn, 'home_mix_tuning_updated_at') == '401.0'
        assert HOME.read(conn, 'home_mix_vibe_updated_at') == '402.0'
        assert HOME.read(conn, 'home_revisit_cursor') == '5'
        assert HOME.read(conn, 'artist_start_music_draft') == '1'
        assert PLAYBACK.read(conn, 'radio_used_seed_menu') == 'menu-9'
        assert TASTE.read(conn, 'rec_selection_paused') == '1'
        assert SYNC.read(conn, 'bridge_paired') == '1'
        assert PREPARATION.read(conn, 'content_fit_version') == 'v9'
        assert REDIRECTS.read(conn, 'relationship_revision') == 7

    store = Store(db_path)
    with closing(store.conn):
        store.init_schema()
        assert local_filename_formats.load(store.settings) == formats
        assert store.history.repository.verified_imports_repaired() == 'fp-abc'
        assert sync_state.stamp(store.conn, 'last_plays_sync_at') == '301.5'
        assert sync_state.stamp(store.conn, 'takeout_imported_at') == '302.5'
        assert sync_state.stamp(store.conn, 'spotify_imported_at') == '303.5'
        assert sync_state.stamp(store.conn, 'spotify_library_imported_at') == '304.5'
        assert store.enrichment_queue.caught_up_at() == 500.0
        assert store.rec_refresh.version() == 'v9'
        assert store.rec_refresh.pending_count() == 7
        assert graph_gap.ready_sql(store.conn) == '1'


def test_runtime_operations_keep_settings_clean_and_reject_direct_writes(store):
    decision = {
        'decision': 'promote',
        'cohort': 'cohort-b',
        'reason': 'Verify runtime writes leave settings empty',
        'at': 10.0,
        'powered': True,
        'basis': 'experiment basis',
        'live_evidence': {'ppr': {'ok': True}, 'cosine': {'ok': True}},
    }
    store.settings.set_setting(experiment_decision_state.KEY, json.dumps([decision]))
    assert experiment_decision_state.records(store.conn) == [decision]

    store.rec_model.set_session_weight('genre:rock', 1.4, now=100.0)
    assert store.settings.get_setting(rec_model_policy.SESSION_WEIGHTS) is not None

    formats = [{'pattern': '{artist} - {title}', 'enabled': True}]
    store.settings.set_setting(local_filename_formats.SETTING, json.dumps(formats))
    assert local_filename_formats.load(store.settings) == formats

    store.settings.set_setting('home_mix_vibe', 'concentrate')
    store.settings.set_setting('rec_selection_paused', '1')
    store.settings.set_setting('rec_selection_paused', '')
    assert store.settings.get_setting('rec_selection_paused') == ''
    store.settings.set_setting('bridge_paired', '1')
    assert store.settings.get_setting('bridge_paired') == '1'

    run_id = store.enrichment_queue.start_run()
    assert run_id
    store.enrichment_queue.save_caught_up_at(250.0)
    assert store.enrichment_queue.caught_up_at() == 250.0

    before_pending = store.rec_refresh.pending_count()
    with store.conn.atomic():
        recording_work_references._changed(store.conn)
        scope = '@app:recipe-2308'
        store.conn.execute(
            "INSERT INTO playlist_scopes(id, kind, provider_playlist_id, origin, adopted) "
            "VALUES (?, 'app', 'recipe-2308', 'tuneconsole', 1)",
            (scope,),
        )
        recipe_id = playlist_recipe_state.reserve_identity(store.conn, scope, 'recipe')
        canvas_id = playlist_recipe_state.reserve_identity(store.conn, scope, 'canvas')
        assert recipe_id == 1 and canvas_id == 1
        assert runtime_metadata_choices.next_identity(store.conn) == 1
        account_id = store.conn.execute(
            "INSERT INTO accounts(label, is_master) VALUES ('Main', 1)"
        ).lastrowid
        rating_actions.append(store.conn, [(account_id, 'vid-rate', None, 'LIKE', 'user', 300.0)])

    assert recording_versions.revision(store.conn) == '1'
    assert store.rec_refresh.pending_count() == before_pending + 1
    rev = store.rec_refresh.revision()
    store.rec_refresh.acknowledge(rev)
    assert store.rec_refresh.pending_count() == 0

    assert dict(store.conn.execute('SELECT key, value FROM settings')) == {}

    for forbidden in (
        'group_input_serial',
        'catalog_identity_version',
        'experiment_decision_history',
        'metadata_runtime_active',
        'auto_sync_plays',
        'discovery:scanned:@artist:42',
    ):
        with pytest.raises(sqlite3.IntegrityError):
            store.settings.set_setting(forbidden, '1')
        with pytest.raises(sqlite3.IntegrityError), store.conn.atomic():
            worker_settings.save(store.conn, forbidden, '1')


def test_already_applied_c382_database_with_orphan_keys_upgrades_through_c384_without_crash(tmp_path, monkeypatch):
    from yt_playlist.core.migrations import retire_orphan_settings_keys

    bound_catalog(monkeypatch)
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path / 'home'))
    c382_index = next(i for i, change in enumerate(regular.CHANGES) if change.name == upgrade.NAME)
    db_path = tmp_path / 'installed_382.db'
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN')
            schema_bootstrap.install_release(conn, 1.)
        with pytest.MonkeyPatch.context() as pre:
            pre.setattr(regular, 'CHANGES', regular.CHANGES[:c382_index + 1])
            migrate(conn, clock=lambda: 1.)
        orphan_rows = [
            *((key, '1') for key in retire_orphan_settings_keys.RETIRED_SETTINGS),
            ('discovery:scanned:@artist:1', '1'),
            ('discovery:scanned:@artist:2', '1'),
        ]
        with conn:
            conn.executemany(
                'INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)',
                [*orphan_rows, ('lastfm_api_key', 'keep-me')],
            )

    store = Store(db_path)
    try:
        store.init_schema()
        assert store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == len(regular.CHANGES)
        assert dict(store.conn.execute('SELECT key, value FROM settings')) == {'lastfm_api_key': 'keep-me'}
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
    finally:
        store.conn.close()

    reopened = Store(db_path)
    try:
        reopened.init_schema()
        assert dict(reopened.conn.execute('SELECT key, value FROM settings')) == {'lastfm_api_key': 'keep-me'}
    finally:
        reopened.conn.close()
