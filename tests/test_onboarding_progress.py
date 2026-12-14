"""Saved progression, normal evidence writers, and the installed cutover."""
import time
from contextlib import closing

import pytest

from tests.conftest import seed_catalog_track
from tests.onboarding_support import publish_live_mix_inputs
from yt_playlist.composition.store import Store
from yt_playlist.rec import account_growth, onboarding


def test_fresh_status_has_no_database_or_feature_reads(store, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('Status must read only saved onboarding state')

    monkeypatch.setattr(store, 'read_view', forbidden)
    store.conn.set_authorizer(lambda *args: 1)
    try:
        before = time.perf_counter()
        state = account_growth.view(store, 1000)
        elapsed = time.perf_counter() - before
        assert not state['complete']
        assert not any(node['unlocked'] for node in state['nodes'] if not node['optional'])
        assert not onboarding.arrival_status(store, 1000)['setup']['complete']
        print(f'Fresh file-only status: {elapsed:.6f}s')
    finally:
        store.conn.set_authorizer(None)


def test_normal_catalog_and_rank_publication_accumulate_without_skipping_stops(store):
    store.tracks.upsert_track('first', 'First song', 'Artist', created_at=10)
    first = store.onboarding_progress.read()
    assert first['unlocked'] == ['first']
    assert not first['facts']['artists_required']
    publish_live_mix_inputs(store, now=20)
    partial = store.onboarding_progress.read()
    assert 'listening' in partial['usable']
    assert partial['unlocked'] == ['first']
    store.onboarding_progress.record(30, usable=('foundation', 'albums', 'discover'))
    assert set(store.onboarding_progress.read()['unlocked']) == set(account_growth.MAIN_PATH[:5])


@pytest.mark.parametrize('storage', ['memory', 'file'])
def test_journaled_first_set_listen_persists_and_updates_artist_completion(tmp_path, storage):
    from yt_playlist.composition import playback_feedback
    from yt_playlist.library import onboarding_evidence
    from yt_playlist.rec import artist_start

    store = Store(':memory:' if storage == 'memory' else tmp_path / 'listener.db')
    with closing(store.conn):
        store.init_schema()
        account = store.accounts.upsert_account('Main', None, True)
        store.tracks.observe_track('starter', 'First song', 'Artist', now=10)
        store.discovery.select_starter_song('starter', 10)
        store.settings.set_setting(artist_start.DRAFT, '1')
        onboarding_evidence.listened(store, 10)
        assert store.onboarding_progress.read()['facts']['artists_required']
        body = dict(videoId='starter', title='First song', artist='Artist',
                    videoVerified=True, outputReady=True, brandKnown=True)

        # Playing a selected song outside the generated set cannot complete setup.
        store.playback_feedback.capture('live', account, body, 20)
        assert playback_feedback.drain(store) == 1
        assert store.onboarding_progress.read()['facts']['artists_required']

        capture = store.playback_feedback.capture('live', account,
            {**body, 'generatedSelection': True, 'newQueueStart': True}, 2000)
        assert playback_feedback.drain(store) == 1
        assert not store.playback_feedback.pending()
        assert store.playback_feedback.repository.has_receipt(capture)
        assert not store.onboarding_progress.read()['facts']['artists_required']
        assert not artist_start.required(store)
        events = store.history.play_events_since(0, include_live=True)
        assert len(events) == 2
        assert playback_feedback.drain(store) == 0
        assert store.history.play_events_since(0, include_live=True) == events


def test_partial_restart_and_completed_reload_keep_earned_progress(tmp_path):
    path = tmp_path / 'listener.db'
    first = Store(path)
    first.init_schema()
    first.onboarding_progress.record(10, usable=('first', 'foundation', 'albums'))
    first.conn.close()
    second = Store(path)
    second.init_schema()
    assert set(second.onboarding_progress.read()['unlocked']) == {'first', 'foundation', 'albums'}
    second.onboarding_progress.record(20, usable=account_growth.MAIN_PATH)
    second.onboarding_progress.record(30, facts={'mixes': False, 'vibes_ready': False})
    second.conn.close()
    third = Store(path)
    third.init_schema()
    state = account_growth.view(third, 40)
    assert state['complete'] and state['main_unlocks_complete_at'] == 20
    assert all(node['unlocked'] for node in state['nodes'] if node['id'] in account_growth.MAIN_PATH)
    third.conn.close()


def test_upgrade_preserves_completed_owner_and_removes_old_settings(tmp_path, monkeypatch):
    from tests.core.predecessor_catalog import seed_entry
    from tests.genre_catalog_support import bound_catalog
    from yt_playlist.core.migrations import regular, schema_bootstrap
    from yt_playlist.core.migrations.onboarding_progress import OLD_KEYS

    bound_catalog(monkeypatch)
    path = tmp_path / 'upgrade.db'
    prior = Store(path)
    with prior.conn.atomic():
        schema_bootstrap.install_release(prior.conn, 1)
    with monkeypatch.context() as predecessor:
        predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:280])
        prior.init_schema()
    seed_entry(prior.conn, 'old', 'Old song', 'Artist')
    prior.settings.set_setting('onboard_setup_complete', '1')
    prior.settings.set_setting('home_main_unlocks_complete_at', '123')
    prior.conn.close()
    upgraded = Store(path)
    upgraded.init_schema()
    assert upgraded.onboarding_progress.read()['setup_complete']
    state = account_growth.view(upgraded, 1000)
    assert state['complete'] and state['main_unlocks_complete_at'] == 123
    assert set(account_growth.MAIN_PATH) <= set(upgraded.onboarding_progress.read()['unlocked'])
    assert not upgraded.conn.execute('SELECT key FROM settings WHERE key IN (?,?,?)', OLD_KEYS).fetchall()
    assert upgraded.conn.execute('SELECT name FROM schema_changes WHERE version=281').fetchone()[0] == 'onboarding_progress_file'
    upgraded.conn.close()
