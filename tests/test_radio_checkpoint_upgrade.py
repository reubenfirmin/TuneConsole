"""Native checkpoint cutover preserves saved ordinary music without provider work."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from yt_playlist.web.radio_persistence import RadioPersistence, restore
from yt_playlist.core import collection_recovery
from yt_playlist.repos import playlist_scopes, radio_storage


def _publish_installed_native(store, state, *, expected=None):
    """Model a committed pre-cutover checkpoint; no production native save API."""
    owner = state['episode_id']
    revision = expected[1] + 1 if expected else 1
    with store.conn.atomic():
        reference = collection_recovery.publish(store.conn, 'radio-session', owner, state)
        scope = playlist_scopes.ensure(store.conn, state['playlist'])
        radio_storage.write_checkpoint(store.conn, owner, state['identity'], scope,
            state['phase'], revision, reference, 100., observed=owner if expected else None)
        store.conn.execute('DELETE FROM radio_queue_items WHERE session_id=?', (owner,))
        for position, track in enumerate(state['tracks']):
            source = store.conn.execute('SELECT id FROM track_sources WHERE video_id=?',
                                        (track['video_id'],)).fetchone()[0]
            status = 'played' if position < state['position'] else 'current' if position == state['position'] else 'queued'
            store.conn.execute('INSERT INTO radio_queue_items VALUES (?,?,?,?,?,?)',
                (owner, position, track['recording_id'], source, track['video_id'], status))
        radio_storage.select_session(store.conn, owner)


def _saved_native(store, *, ordinary=False, missing_local=False):
    account = store.accounts.upsert_account('checkpoint-owner', None, True)
    videos = ['upgrade-a', 'upgrade-b', 'upgrade-a']
    for index, video in enumerate(dict.fromkeys(videos)):
        store.tracks.upsert_track(video, f'Saved song {index}', f'Artist {index}', duration_s=9000)
    details = store.radio_catalog.details(list(dict.fromkeys(videos)))
    tracks = [deepcopy(details[video]) for video in videos]
    source_ids = [store.conn.execute('SELECT id FROM track_sources WHERE video_id=?', (video,)).fetchone()[0]
                  for video in videos]
    if ordinary:
        entries = [(source, track['recording_id'], f'saved:{index}', 'youtube', source)
                   for index, (source, track) in enumerate(zip(source_ids, tracks))]
        local_id = store.playlists.create_device_playlist('Saved Radio', entries, generated=True)
    else:
        local_id = store.playlists.upsert_playlist(account, 'PL_UPGRADE', 'Saved Radio', 3, 'saved', 1)
        store.playlists.set_playlist_tracks(local_id, source_ids)
        with store.conn:
            for index, source in enumerate(source_ids):
                store.conn.execute('UPDATE playlist_items SET recording_id=?,recording_reference=?,playback_source_policy=?,source_pin_id=? '
                                   'WHERE playlist_id=? AND position=?',
                                   (tracks[index]['recording_id'], f'saved:{index}', 'youtube', source, local_id, index))
    state = {'version': 2, 'phase': 'playing', 'episode_id': 'old-native-episode',
        'identity': account, 'playlist': 'PL_UPGRADE', 'local_id': None if missing_local else local_id,
        'title': 'Saved Radio', 'tracks': tracks, 'heard': deepcopy(tracks[:2]),
        'position': 1, 'furthest': 1, 'transition': 1, 'started_at': 100,
        'choices': {videos[1]: {'id': 'choice', 'menu_id': 'menu'}}, 'launch_id': 'saved-launch',
        'tuning': {}, 'rejected': [], 'directions': {'active': 1, 'slots': [None] * 4,
            'revision': 7, 'menu_id': 'saved-menu', 'feedback': {}, 'decay': {'2': 9}},
        'pending': deepcopy(tracks[0]), 'pending_sent': True,
        'pending_result': {'status': 'unknown'}, 'pending_started_at': 101}
    assert store.radio_checkpoints.reserve_launch('saved-launch', state['episode_id'])
    _publish_installed_native(store, state)
    return state, local_id


@pytest.mark.parametrize('ordinary,missing_local', [(False, False), (True, False), (False, True)])
def test_checkpoint_upgrade_keeps_episode_order_history_and_saved_playlist(store, ordinary, missing_local):
    original, old_id = _saved_native(store, ordinary=ordinary, missing_local=missing_local)
    old_playlist = deepcopy(store.playlists.device_playlist(old_id))
    persistence = RadioPersistence(store.radio_checkpoints)

    upgraded = persistence.upgrade_native(store, now=500)

    assert upgraded['app_owned'] is True and upgraded['identity'] is None
    assert upgraded['episode_id'] == original['episode_id']
    assert upgraded['launch_id'] == original['launch_id']
    assert upgraded['heard'] == original['heard']
    assert upgraded['position'] == upgraded['furthest'] == 1
    assert upgraded['transition'] == 1
    assert upgraded['directions'] == original['directions']
    assert 'pending' not in upgraded and 'pending_result' not in upgraded
    assert [track['recording_id'] for track in upgraded['tracks']] == [track['recording_id'] for track in original['tracks']]
    saved = store.playlists.device_playlist(upgraded['local_id'])
    assert [row['recording_id'] for row in saved['entries']] == [track['recording_id'] for track in original['tracks']]
    if not missing_local:
        assert [(row['recording_reference'], row['playback_source_policy'], row['source_pin_id'])
                for row in saved['entries']] == [(row['recording_reference'], row['playback_source_policy'], row['source_pin_id'])
                                               for row in old_playlist['entries']]
    assert store.playlists.device_playlist(old_id) == old_playlist
    assert (upgraded['local_id'] == old_id) is ordinary
    assert store.radio_checkpoints.launch_receipts()['saved-launch'] == original['episode_id']
    header = store.radio_checkpoints.repository.checkpoint_facts()['header']
    assert header['account_id'] is None
    assert not {'operation_json', 'seeded_recovery'} & header.keys()
    # Reopen uses one format/runtime and cannot replay the retired provider receipt.
    reopened = RadioPersistence(store.radio_checkpoints)
    assert reopened.upgrade_native(store, now=501) == reopened.load() == upgraded
    candidates = SimpleNamespace(retain=lambda tracks: None)
    session = restore(upgraded, None, None, candidates)
    assert session.app_owned and session.heard == original['heard'] and session.local_id == upgraded['local_id']


def test_checkpoint_upgrade_is_deferred_while_activity_is_paused(store):
    _, local_id = _saved_native(store)
    persistence = RadioPersistence(store.radio_checkpoints, paused=lambda: True)
    before, token = store.radio_checkpoints.load()
    playlists = store.playlists.get_playlists()
    assert persistence.upgrade_native(store, now=500) is None
    assert store.radio_checkpoints.load() == (before, token)
    assert store.playlists.get_playlists() == playlists
    assert store.playlists.device_playlist(local_id)


def test_checkpoint_upgrade_rolls_back_import_if_checkpoint_publication_fails(store, monkeypatch):
    _saved_native(store)
    persistence = RadioPersistence(store.radio_checkpoints)
    before = store.radio_checkpoints.load()
    playlists = store.playlists.get_playlists()
    token = persistence.revision

    def failed(*args, **kwargs):
        raise OSError('private publication failure')

    monkeypatch.setattr(store.radio_checkpoints, 'save', failed)
    with pytest.raises(OSError, match='publication failure'):
        persistence.upgrade_native(store, now=500)
    assert store.radio_checkpoints.load() == before
    assert store.playlists.get_playlists() == playlists
    assert persistence.revision == token


def test_checkpoint_upgrade_cannot_repoint_a_newer_saved_revision(store):
    original, local_id = _saved_native(store, ordinary=True)
    _, token = store.radio_checkpoints.load()
    replacement = deepcopy(original)
    replacement['phase'] = 'stopped'
    _publish_installed_native(store, replacement, expected=token)
    before = store.radio_checkpoints.load()
    upgraded = {**original, 'identity': None, 'app_owned': True, 'local_id': local_id}

    with pytest.raises(ValueError, match='changed before'):
        store.radio_checkpoints.upgrade_native(json.dumps(upgraded), expected=token)

    assert store.radio_checkpoints.load() == before
