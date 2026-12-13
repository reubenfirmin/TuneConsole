"""Fixtures that model a saved native Radio session from before app-owned playlists."""
from copy import deepcopy
import json
from types import SimpleNamespace


from yt_playlist.repos import collection_documents, playlist_scopes, radio_storage


def _publish_installed_native(store, state, *, expected=None):
    """Model a committed pre-cutover checkpoint; no production native save API."""
    owner = state['episode_id']
    revision = expected[1] + 1 if expected else 1
    with store.conn.atomic():
        reference = collection_documents.publish(store.conn, 'radio-session', owner, state)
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
    if 'launch_id' in {row[1] for row in store.conn.execute('PRAGMA table_info(radio_sessions)')}:
        assert store.radio_checkpoints.reserve_launch('saved-launch', state['episode_id'])
    else:
        with store.conn.atomic():
            store.conn.execute(
                "INSERT INTO radio_sessions(id,status,launch_ids) VALUES (?,'reserved',?)",
                (state['episode_id'], json.dumps(['saved-launch'])),
            )
    _publish_installed_native(store, state)
    return state, local_id


