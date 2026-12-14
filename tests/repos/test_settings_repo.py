"""DAO suite for SettingsRepo (key/value app settings)."""
import json

import pytest


def test_get_set_and_default(store):
    assert store.settings.get_setting("k") is None
    assert store.settings.get_setting("k", "fallback") == "fallback"
    store.settings.set_setting("k", "v")
    assert store.settings.get_setting("k") == "v"
    store.settings.set_setting("k", "v2")                # INSERT OR REPLACE
    assert store.settings.get_setting("k") == "v2"


def test_set_none_stores_empty_string(store):
    store.settings.set_setting("k", None)
    assert store.settings.get_setting("k") == ""


def test_setting_persists_on_the_shared_connection(store):
    store.settings.set_setting("lastfm_api_key", "abc")
    assert store.conn.execute("SELECT value FROM settings WHERE key='lastfm_api_key'").fetchone()[0] == "abc"
    assert store.settings.get_setting("lastfm_api_key") == "abc"


@pytest.mark.parametrize('key,before,after', [
    ('last_plays_sync_at', '12.0', '24.0'),
    ('catalog_artist_identity_sweep', '{"cursor": 1}', '{"cursor": 2}'),
])
@pytest.mark.parametrize('method', ['set_setting', 'delete_setting'])
@pytest.mark.parametrize('outer', ['atomic', 'transaction'])
def test_internal_document_updates_preserve_caller_rollback(store, key, before, after, method, outer):
    store.settings.set_setting(key, before)
    with pytest.raises(RuntimeError, match='abort caller'):
        with store._lock:
            if outer == 'transaction':
                store.conn.execute('BEGIN IMMEDIATE')
            with store.conn.atomic(join=outer == 'transaction'):
                if method == 'set_setting':
                    store.settings.set_setting(key, after)
                    assert store.settings.get_setting(key) == after
                else:
                    store.settings.delete_setting(key)
                    assert store.settings.get_setting(key) is None
                assert store.conn.in_transaction
                raise RuntimeError('abort caller')
    if outer == 'transaction':
        store.conn.rollback()
    assert store.settings.get_setting(key) == before


@pytest.mark.parametrize('method', ['set_setting', 'set_values', 'publish_values'])
def test_import_stamps_use_named_setting_through_all_settings_writers(store, method):
    from yt_playlist.repos import sync_state

    write = getattr(store.settings, method)
    if method == 'set_setting':
        write('takeout_imported_at', '123')
    else:
        write({'takeout_imported_at': '123'})
    assert store.settings.get_setting('takeout_imported_at') == '123'
    assert sync_state.stamp(store.conn, 'takeout_imported_at') == '123'
    assert store.conn.execute("SELECT 1 FROM settings WHERE key='takeout_imported_at'").fetchone() is None


def test_namespace_lookup_treats_sql_pattern_characters_literally(store):
    for key in ("gc_!%:one", "gc_!%:two", "gcX!%:one", "gc_!anything:one", "other"):
        store.settings.set_setting(key, key)
    assert store.settings.get_settings_with_prefix("gc_!%:") == {
        "gc_!%:one": "gc_!%:one", "gc_!%:two": "gc_!%:two"}


def test_saved_output_file_failure_preserves_both_output_and_ordinary_settings(store, monkeypatch):
    from yt_playlist.repos.recommendation_outputs import RADIO_SEED_OWNER, saved_reference

    store.settings.set_values({'radio_seed_offer': '{"tracks": [], "menu_id": "m1"}', 'personal': 'before'})
    original = saved_reference(store.conn, RADIO_SEED_OWNER)
    assert original['menu_id'] == 'm1'
    def failed(*args, **kwargs):
        assert not store.conn.in_transaction
        raise OSError('disk full')
    with monkeypatch.context() as patch:
        patch.setattr(store.settings.files, 'publish_reserved', failed)
        with pytest.raises(OSError, match='disk full'):
            store.settings.set_values({'radio_seed_offer': '{"tracks": [], "menu_id": "m2"}', 'personal': 'after'})
    assert saved_reference(store.conn, RADIO_SEED_OWNER) == original
    assert store.settings.get_setting('radio_seed_offer') == '{"tracks": [], "menu_id": "m1"}'
    assert store.settings.get_setting('personal') == 'before'
    assert not store.conn.in_transaction
    with store.read_snapshot() as snapshot:
        assert snapshot.store.settings.get_setting('radio_seed_offer') == '{"tracks": [], "menu_id": "m1"}'
    with store._lock, store.conn.atomic():
        store.settings.set_setting('after-failure', 'confirmed')
    assert store.settings.get_setting('radio_seed_offer') == '{"tracks": [], "menu_id": "m1"}'
    assert store.settings.get_setting('personal') == 'before'


def test_replaced_import_job_cannot_be_overwritten_after_its_file_write(store, monkeypatch):
    account = store.accounts.upsert_account('Main', None, True)
    store.settings.save_spotify_import_job({'status': 'running', 'account_id': account})
    completion = {**store.settings.spotify_import_job(), 'status': 'complete'}
    publish = store.settings.recovery.publish_reserved
    replaced = False
    def race(*args, **kwargs):
        nonlocal replaced
        assert not store.conn.in_transaction
        reference = publish(*args, **kwargs)
        if not replaced:
            replaced = True
            store.settings.save_spotify_import_job({'status': 'running', 'account_id': account, 'phase': 'import'})
        return reference
    with monkeypatch.context() as patch:
        patch.setattr(store.settings.recovery, 'publish_reserved', race)
        with pytest.raises(ValueError, match='replaced or updated'):
            store.settings.save_spotify_import_job(completion)
    current = store.settings.spotify_import_job()
    assert current['phase'] == 'import'
    assert current['status'] == 'running'
    assert current['_job_revision'] != completion['_job_revision']
    assert not store.conn.in_transaction


def test_transfer_revision_is_rechecked_after_its_file_write(store, monkeypatch):
    account = store.accounts.upsert_account('Main', None, True)
    initial = {'creation_phase': 'created', 'marker': 'marker', 'ytm_playlist_id': 'remote',
               'source_video_ids': ['first'], 'complete': False}
    store.settings.save_spotify_transfer(account, 'fingerprint', initial)
    pending = store.settings.spotify_transfer_receipts(account)['fingerprint']
    publish = store.settings.recovery.publish_reserved
    replaced = False

    def race(*args, **kwargs):
        nonlocal replaced
        assert not store.conn.in_transaction
        reference = publish(*args, **kwargs)
        if not replaced:
            replaced = True
            store.settings.save_spotify_transfer(account, 'fingerprint', {
                **pending, 'source_video_ids': ['first', 'second']})
        return reference

    with monkeypatch.context() as patch:
        patch.setattr(store.settings.recovery, 'publish_reserved', race)
        with pytest.raises(ValueError, match='stale revision'):
            store.settings.save_spotify_transfer(account, 'fingerprint', {**pending, 'complete': True})
    current = store.settings.spotify_transfer_receipts(account)['fingerprint']
    assert current['source_video_ids'] == ['first', 'second']
    assert current['complete'] is False
    assert current['marker'] == 'marker'
    assert current['ytm_playlist_id'] == 'remote'
    assert current['_receipt_revision'] != pending['_receipt_revision']
    assert not store.conn.in_transaction


def test_experiment_history_rejects_a_stale_append_with_other_settings(store):
    key = 'ppr_experiment_decisions'
    first = {'decision': 'retire', 'cohort': 'all', 'reason': 'first observation', 'at': 10,
             'powered': False, 'basis': 'observation', 'live_evidence': {'ppr': {}, 'cosine': {}}}
    store.settings.set_setting(key, json.dumps([first]))
    second = {**first, 'reason': 'newer observation', 'at': 11}
    stale = {**first, 'reason': 'stale observation', 'at': 12}
    store.settings.set_setting(key, json.dumps([first, second]))
    with pytest.raises(ValueError, match='cannot be rewritten'):
        store.settings.set_values({key: json.dumps([first, stale]), 'personal': 'stale'})
    assert json.loads(store.settings.get_setting(key)) == [first, second]
    assert store.settings.get_setting('personal') is None
    assert not store.conn.in_transaction
