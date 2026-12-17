"""Schema hygiene: no JSON or internal runtime state stored in SQLite settings (#2308)."""
from contextlib import closing
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.genre_catalog_support import bound_catalog
from yt_playlist.composition.store import Store
from yt_playlist.core import rec_model_policy
from yt_playlist.library import local_filename_formats
from yt_playlist.repos import (
    experiment_decision_state,
    playlist_recipe_state,
    rating_actions,
    recording_versions,
    recording_work_references,
    runtime_metadata_choices,
    worker_settings,
)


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


def test_runtime_operations_keep_settings_clean_and_reject_direct_writes(store):
    decision = {
        'decision': 'promote',
        'cohort': 'cohort-b',
        'reason': 'Verify runtime writes leave settings empty',
        'at': 10.0,
        'share': 1.,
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


