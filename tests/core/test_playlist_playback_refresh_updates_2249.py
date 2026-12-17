"""Playlist lifecycle and completed playback publish refresh in their owner transaction."""
import json

import pytest

def revision(store):
    return store.conn.execute('SELECT refresh_revision FROM rec_vibe_pending WHERE position=0').fetchone()[0]


@pytest.mark.parametrize('generated', [False, True])
@pytest.mark.parametrize('empty', [False, True])
def test_create_retry_retire_and_generated_item_exclusion(store, generated, empty):
    account = store.accounts.upsert_account('main', None, True)
    entry = store.tracks.upsert_track('video', 'Song', 'Artist')
    entries = [] if empty else [(entry, None, None)]
    before = revision(store)
    playlist = store.playlists.create_device_playlist('Playlist', entries, generated=generated,
        allow_empty=True, account_id=account, creation_key='retry')
    assert revision(store) == before + 1
    assert store.playlists.create_device_playlist('Playlist', entries, generated=generated,
        allow_empty=True, account_id=account, creation_key='retry') == playlist
    assert revision(store) == before + 1
    store.playlists.set_playlist_tracks(playlist, [entry] * 50)
    assert revision(store) == before + 1 + (not generated)
    before = revision(store)
    store.playlists.remove_playlist(playlist)
    assert revision(store) == before + 1
    store.playlists.remove_playlist(playlist)
    assert revision(store) == before + 1


def test_provider_snapshot_creation_and_changes_notify_once(store):
    account = store.accounts.upsert_account('main', None, True)
    entry = store.tracks.upsert_track('video', 'Song', 'Artist')
    before = revision(store)
    playlist = store.playlists.publish_playlist_snapshot(account, 'LM', 'Liked', [entry] * 30, 1.,
        expected_revision=store.playlists.playlist_revision(account, 'LM'))
    assert revision(store) == before + 1
    before = revision(store)
    store.playlists.publish_playlist_snapshot(account, 'LM', 'Liked', [entry] * 30, 2.,
        expected_revision=store.playlists.playlist_revision(account, 'LM'))
    assert revision(store) == before
    store.playlists.publish_playlist_snapshot(account, 'LM', 'Liked', [], 3.,
        expected_revision=store.playlists.playlist_revision(account, 'LM'))
    assert revision(store) == before + 1
    assert store.playlists.get_playlist_track_ids(playlist) == []
    before = revision(store)
    store.playlists.upsert_playlist(account, 'empty-remote', 'Empty', 0, '', 4.)
    assert revision(store) == before + 1
    store.playlists.upsert_playlist(account, 'empty-remote', 'Renamed', 0, '', 5.)
    assert revision(store) == before + 1


@pytest.mark.parametrize('generated', [False, True])
def test_empty_recovery_and_creation_rollback(store, generated):
    account = store.accounts.upsert_account('main', None, True)
    before = revision(store)
    playlist = store.playlists.repository.restore_saved_playlist('Recovered', [], account_id=account,
        remote='recovery-mirror', remote_positions=[], generated=generated, now=1.)
    assert revision(store) == before + 1
    assert store.playlists.get_playlist_track_ids(playlist) == []
    with pytest.raises(RuntimeError, match='abort'), store.conn.atomic():
        created = store.playlists.create_device_playlist('Rollback', [], allow_empty=True, generated=generated)
        assert revision(store) == before + 2
        raise RuntimeError('abort')
    assert revision(store) == before + 1
    assert not store.conn.execute('SELECT 1 FROM playlists WHERE id=?', (created,)).fetchone()


def test_curation_changes_noops_and_description_only_updates(store):
    playlist = store.playlists.create_device_playlist('Generated', [], generated=True, allow_empty=True)
    scope = store.conn.execute('SELECT playlist_scope_id FROM playlists WHERE id=?', (playlist,)).fetchone()[0]
    before = revision(store)
    store.playlists.set_playlist_group(scope, 'Favorites')
    assert revision(store) == before + 1
    store.playlists.set_playlist_group(scope, 'Favorites')
    assert revision(store) == before + 1
    store.playlists.repository.adopt_generated_playlist(scope, 'My playlist')
    assert revision(store) == before + 2
    store.playlists.repository.adopt_generated_playlist(scope, 'New description')
    assert revision(store) == before + 2
    store.playlists.set_playlist_provenance(scope, origin='ordinary', adopted=True)
    assert revision(store) == before + 3
    store.playlists.set_playlist_provenance(scope, origin='ordinary', adopted=True, description='Text')
    assert revision(store) == before + 3
    with pytest.raises(RuntimeError, match='abort'), store.conn.atomic():
        store.playlists.set_playlist_group(scope, None)
        assert revision(store) == before + 4
        raise RuntimeError('abort')
    assert revision(store) == before + 3


@pytest.mark.parametrize('kind', ['track_exit', 'bye', 'ended', 'tick', 'state', 'next', 'pause'])
def test_playback_kinds_duplicate_capture_and_rollback(store, kind):
    account = store.accounts.upsert_account('main', None, True)
    before = revision(store)
    payload = json.dumps({'capture_id': 'capture'})
    event = store.player_events.record_player_event(account, kind, None, 10., 20., None, payload, 1.,
                                                   capture_id='capture')
    expected = before + (kind in ('track_exit', 'bye', 'ended'))
    assert revision(store) == expected
    assert store.player_events.record_player_event(account, kind, None, 10., 20., None, payload, 1.,
                                                   capture_id='capture') == event
    assert revision(store) == expected
    with pytest.raises(RuntimeError, match='abort'), store.conn.atomic():
        store.player_events.record_player_event(account, kind, None, 10., 20., None, '{}', 2.)
        raise RuntimeError('abort')
    assert revision(store) == expected
    assert store.conn.execute('SELECT count(*) FROM player_events').fetchone()[0] == 1
