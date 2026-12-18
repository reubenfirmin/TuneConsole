"""Acceptance checks for one local playlist and its optional provider projection."""

from copy import deepcopy
import json
from types import SimpleNamespace

import pytest


class MirrorClient:
    def __init__(self):
        self.playlists = {}
        self.creations = 0
        self.writes = 0
        self.fail_after_create = False
        self.fail_after_add = False
        self.next_handle = 0
        self.requirements = []

    def _track(self, video):
        self.next_handle += 1
        return {'videoId': video, 'setVideoId': f'handle-{self.next_handle}',
                'title': video, 'artists': [{'name': 'Artist'}]}

    def get_library_playlists(self, limit=None):
        return [{'playlistId': key, 'title': row['title'], 'description': row['description']}
                for key, row in self.playlists.items()]

    def create_playlist(self, title, description, *, video_ids=None):
        self.creations += 1
        identity = f'PL_MIRROR_{self.creations}'
        self.playlists[identity] = {'title': title, 'description': description,
                                    'tracks': [self._track(video) for video in video_ids or []]}
        if self.fail_after_create:
            self.fail_after_create = False
            raise OSError('create acknowledgement lost')
        return identity

    def get_playlist(self, identity, limit=None):
        if identity not in self.playlists:
            error = OSError('playlist missing')
            error.response = SimpleNamespace(status_code=404)
            raise error
        row = self.playlists[identity]
        return {**deepcopy(row), 'trackCount': len(row['tracks'])}

    def add_playlist_items(self, identity, videos, *, duplicates=False):
        self.writes += 1
        self.playlists[identity]['tracks'].extend(self._track(video) for video in videos)
        if self.fail_after_add:
            self.fail_after_add = False
            raise OSError('add acknowledgement lost')
        return {'status': 'STATUS_SUCCEEDED'}

    def ensure_playlist_items(self, identity, items, *, exact=False):
        """Simulate an extension which handles its requirement immediately.

        Dedicated extension tests exercise its independent persistence/retry loop.
        Backend callers receive no acknowledgement, even with this fast browser.
        """
        self.requirements.append(deepcopy(items))
        if exact and items:
            tracks = list(self.playlists[identity]['tracks'])
            used = set()
            matched = []
            for item in items:
                idx = next((i for i, track in enumerate(tracks)
                            if i not in used and track['videoId'] in item['videoIds']), -1)
                if idx >= 0:
                    used.add(idx)
                matched.append(idx)
            extras = [track for i, track in enumerate(tracks) if i not in used]
            if extras and all(track.get('setVideoId') for track in extras):
                self.remove_playlist_items(identity, extras)
            present = {track['videoId'] for track in self.playlists[identity]['tracks']}
            missing = []
            for item, idx in zip(items, matched):
                if idx < 0 and not present.intersection(item['videoIds']):
                    missing.append(item['videoId'])
                    present.add(item['videoId'])
            for start in range(0, len(missing), 100):
                try:
                    self.add_playlist_items(identity, missing[start:start + 100])
                except OSError:
                    pass
            return
        present = {track['videoId'] for track in self.playlists[identity]['tracks']}
        missing = [item['videoId'] for item in items if not present.intersection(item['videoIds'])]
        for start in range(0, len(missing), 100):
            try:
                self.add_playlist_items(identity, missing[start:start + 100])
            except OSError:
                pass

    def remove_playlist_items(self, identity, tracks):
        self.writes += 1
        handles = {track['setVideoId'] for track in tracks}
        self.playlists[identity]['tracks'] = [track for track in self.playlists[identity]['tracks']
                                               if track['setVideoId'] not in handles]
        return {'status': 'STATUS_SUCCEEDED'}

    def edit_playlist(self, identity, **changes):
        self.writes += 1
        if 'title' in changes:
            self.playlists[identity]['title'] = changes['title']
        if 'moveItem' in changes:
            move = changes['moveItem']
            handle, successor = (move, None) if isinstance(move, str) else move
            tracks = self.playlists[identity]['tracks']
            moved = next(track for track in tracks if track['setVideoId'] == handle)
            tracks.remove(moved)
            position = next((i for i, track in enumerate(tracks)
                             if track['setVideoId'] == successor), len(tracks))
            tracks.insert(position, moved)
        return 'STATUS_SUCCEEDED'

    def delete_playlist(self, identity):
        self.writes += 1
        del self.playlists[identity]
        return 'STATUS_SUCCEEDED'


class SubstitutingMirror(MirrorClient):
    """Provider transport with a real SDK read and one substituted Music video."""
    replace_item_identity = False
    substitute_position = 0
    substitute_playback = 'music-substitute'

    def get_playlist(self, identity, limit=None):
        detail = super().get_playlist(identity, limit=limit)
        return self.read_detail(identity, detail)

    @classmethod
    def read_detail(cls, identity, detail):
        from tests.core.test_playlist_page_accounting import first as music_page, item, substituted_item
        from tests.test_saved_album_snapshot import _production_client

        rows = []
        for position, track in enumerate(detail['tracks']):
            playable = cls.substitute_playback if position == cls.substitute_position else track['videoId']
            if cls.replace_item_identity:
                rows.append(substituted_item(track['videoId'], playable, track['setVideoId']))
                continue
            row = item(playable)
            row['musicResponsiveListItemRenderer']['playlistItemData']['videoId'] = track['videoId']
            row['musicResponsiveListItemRenderer']['menu'] = {'menuRenderer': {'items': [
                {'menuServiceItemRenderer': {'serviceEndpoint': {'playlistEditEndpoint': {'actions': [
                    {'setVideoId': track['setVideoId'], 'removedVideoId': playable}]}}}}]}}
            rows.append(row)
        response = music_page(rows, count=len(rows))
        header = response['contents']['twoColumnBrowseResultsRenderer']['tabs'][0][
            'tabRenderer']['content']['sectionListRenderer']['contents'][0]['musicResponsiveHeaderRenderer']
        header['buttons'][1]['musicPlayButtonRenderer']['playNavigationEndpoint'][
            'watchEndpoint']['playlistId'] = identity
        sdk, _ = _production_client([response])
        parsed = sdk.get_playlist(identity, limit=None)
        return {**parsed, 'title': detail['title'], 'description': detail['description']}


class FullySubstitutingMirror(SubstitutingMirror):
    """The real incident: playlistItemData follows playback; the rating target does not."""
    replace_item_identity = True


def settle_mirror(playlists, playlist, clients, **options):
    """Run independent observations after the fixture extension handles its command."""
    for _ in range(3):
        status = playlists.reconcile_mirror(playlist, clients, **options)
        if status != 'pending_update':
            return status
    return status


def _video(store, video):
    source = store.tracks.upsert_track(video, video, 'Artist', available=True)
    return source, store.tracks.catalog_subject(source)['recording_id'], None


def _local(store, tmp_path, name='local-only'):
    from yt_playlist.library.local_music import file_revision

    path = tmp_path / f'{name}.mp3'
    path.write_bytes(b'local audio fixture')
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
        'files': {name: {'root': str(tmp_path), 'file': path.name,
                         'revision': file_revision(path.stat()), 'title': name,
                         'artist': 'Artist', 'duration': 180, 'tagged': True}}}, 1)
    row = store.conn.execute('''SELECT s.id,s.recording_id,r.identity_key FROM track_sources s
        JOIN recordings r ON r.id=s.recording_id WHERE s.local_id=?''', (name,)).fetchone()
    return row['id'], row['recording_id'], row['identity_key'].removeprefix('@local-recording:')


def _playlist(store, account, *videos):
    return store.playlists.create_device_playlist('Songs', [_video(store, video) for video in videos],
                                                  account_id=account)


def test_occurrence_context_uses_the_mirror_index_without_replacing_local_only_songs(store, tmp_path):
    account = store.accounts.upsert_account('main', None, True)
    one = _video(store, 'one')
    playlist = store.playlists.create_device_playlist('Songs', [
        one, _local(store, tmp_path), _video(store, 'two'), one], account_id=account)
    saved = store.playlists.device_playlist(playlist)
    first, local, second, repeated = saved['entries']
    client = MirrorClient()
    assert store.youtube.occurrence_playback_context(playlist, first['id'], 'one') is None
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    # A partial mirror cannot play the entire queue, but its exact source can
    # open inside the growing provider playlist while the app owns transitions.
    assert store.youtube.playback_plan(playlist) == {'kind': 'local'}
    context = store.youtube.occurrence_playback_context
    assert context(playlist, first['id'], 'one') == {'provider_id': 'PL_MIRROR_1', 'index': 0}
    assert context(playlist, second['id'], 'two') == {'provider_id': 'PL_MIRROR_1', 'index': 1}
    assert context(playlist, repeated['id'], 'one') == {'provider_id': 'PL_MIRROR_1', 'index': 2}
    assert context(playlist, local['id'], 'one') is None
    assert context(playlist, first['id'], 'two') is None
    assert context(playlist + 100, first['id'], 'one') is None
    assert store.playlists.device_playlist(playlist) == saved

    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append',
                                         added=[_video(store, 'three')])
    assert context(playlist, first['id'], 'one') is None  # Do not hand off a stale mirror.
    assert context(playlist, first['id'], 'one', allow_pending_append=True) == {
        'provider_id': 'PL_MIRROR_1', 'index': 0}
    appended = store.playlists.device_playlist(playlist)['entries'][-1]
    assert context(playlist, appended['id'], 'three', allow_pending_append=True) is None
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert context(playlist, repeated['id'], 'one')['index'] == 2
    state = store.youtube.mirror_state(playlist)
    assert store.youtube.repository.set_mirror_attempt(playlist, state['local_revision'],
        {'kind': 'conflict', 'reason': 'concurrent_edits'})
    assert context(playlist, first['id'], 'one') is None
    assert context(playlist, first['id'], 'one', allow_pending_append=True) is None
    # A mirror conflict blocks dispatch, not independent playback evidence.


def test_pending_append_context_cannot_keep_a_removed_or_replaced_mirror_sequence(store):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one', 'two', 'three')
    assert settle_mirror(store.youtube, playlist, {account: MirrorClient()}) == 'confirmed'
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                                         occurrence=saved['entries'][1]['id'])
    # Even the unchanged first song must not authorize dispatch using a mirror
    # whose middle was removed; only a pure append retains confirmed positions.
    assert store.youtube.occurrence_playback_context(
        playlist, saved['entries'][0]['id'], 'one', allow_pending_append=True) is None


def test_conflicting_youtube_edit_never_replays_an_uncertain_write(store):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one', 'two')
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    remote = store.playlists.get_playlist(playlist).provider_playlist_id
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                                         occurrence=saved['entries'][1]['id'])
    client.playlists[remote]['tracks'].append(client._track('three'))

    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'conflict'
    assert store.youtube.playback_plan(playlist) == {'kind': 'local'}
    writes = client.writes
    saved = store.playlists.device_playlist(playlist)
    client.playlists[remote]['tracks'][-1].pop('setVideoId')
    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'conflict'
    assert store.youtube.playback_plan(playlist) == {'kind': 'local'}
    client.playlists[remote]['tracks'][-1]['setVideoId'] = 'handle-restored'
    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'conflict'
    assert client.writes == writes
    assert store.playlists.device_playlist(playlist) == saved
    # When a later complete provider read agrees, recover without another edit.
    client.playlists[remote]['tracks'] = client.playlists[remote]['tracks'][:1]
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert client.writes == writes
    assert [track['videoId'] for track in client.playlists[remote]['tracks']] == ['one']
    assert [entry['video_id'] for entry in store.youtube.mirror_state(playlist)['entries']] == ['one']


def test_matching_local_and_youtube_append_advances_the_confirmed_baseline(store):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one')
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append',
                                         added=[_video(store, 'two')])
    client.playlists['PL_MIRROR_1']['tracks'].append(client._track('two'))
    writes = client.writes

    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert client.writes == writes
    assert [item['video_id'] for item in store.youtube.mirror_state(playlist)['entries']] == [
        'one', 'two']
    assert store.youtube.playback_plan(playlist)['kind'] == 'provider'


@pytest.mark.parametrize('attempt_kind', ['conflict', 'update', None])
@pytest.mark.parametrize('observed', [[], ['one'], ['two', 'one', 'one'],
                                    ['extra', 'one', 'two', 'one', 'one'], ['one', 'three']])
def test_generated_playlist_repairs_any_observed_sequence_to_its_saved_occurrences(store, attempt_kind, observed):
    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.create_device_playlist('Chosen Mix Tape',
        [_video(store, video) for video in ('one', 'two', 'one')], account_id=account, generated=True)
    remote = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: remote}) == 'confirmed'
    saved = store.playlists.device_playlist(playlist)
    state = store.youtube.mirror_state(playlist)
    if attempt_kind:
        assert store.youtube.repository.set_mirror_attempt(playlist, state['local_revision'],
            {'kind': attempt_kind, 'reason': 'interrupted_update', 'marker': 'interrupted',
             'videos': ['one', 'two', 'one'], 'items': store.youtube.transfer_projection(playlist)[0],
             'title': state['title'], 'local_revision': state['local_revision']})
    remote.playlists['PL_MIRROR_1']['tracks'] = [remote._track(video) for video in observed]
    remote.playlists['PL_MIRROR_1']['title'] = 'Changed on YouTube'

    assert settle_mirror(store.youtube, playlist, {account: remote}) == 'confirmed'

    assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']] == ['one', 'two', 'one']
    assert remote.playlists['PL_MIRROR_1']['title'] == 'Chosen Mix Tape'
    assert store.playlists.device_playlist(playlist) == saved
    assert store.youtube.mirror_state(playlist)['mirror_attempt'] is None
    assert store.youtube.playback_plan(playlist)['kind'] == 'provider'
    writes = remote.writes
    assert settle_mirror(store.youtube, playlist, {account: remote}) == 'confirmed'
    assert remote.writes == writes  # Once repaired, readback does not rewrite the queue.


def test_generated_partial_write_recovers_the_latest_saved_order_after_restart(store, tmp_path, monkeypatch):
    from yt_playlist.core import sqlite as sqlite3
    from contextlib import closing
    from yt_playlist.composition.store import Store

    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.create_device_playlist('Chosen Mix Tape',
        [_video(store, video) for video in ('one', 'two')], account_id=account, generated=True)
    remote = MirrorClient()
    add = remote.add_playlist_items
    calls = []

    def interrupted(identity, videos, **options):
        calls.append(list(videos))
        add(identity, videos[:1], **options)
        raise OSError('connection lost after saving the first occurrence')

    monkeypatch.setattr(remote, 'add_playlist_items', interrupted)
    assert store.youtube.reconcile_mirror(playlist, {account: remote}) == 'pending_update'
    assert calls == [['one', 'two']]
    assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']] == ['one']
    attempt = store.youtube.mirror_state(playlist)['mirror_attempt']
    attempt['started_at'] = 1  # The unconfirmed write predates this restart.
    assert store.youtube.repository.set_mirror_attempt(playlist, attempt['local_revision'], attempt)

    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove', occurrence=saved['entries'][0]['id'])
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append', added=[_video(store, 'three')])
    saved = store.playlists.device_playlist(playlist)
    path = tmp_path / 'restart.db'
    with closing(sqlite3.connect(path)) as snapshot:
        store.conn.backup(snapshot)
    import shutil
    from yt_playlist.core import file_paths
    from yt_playlist.repos.state_document_files import PLAYBACK
    shutil.copytree(PLAYBACK.directory(store.conn),
                    file_paths.root_for_database(path, None, 'playback-documents'),
                    dirs_exist_ok=True)
    monkeypatch.setattr(remote, 'add_playlist_items',
        lambda identity, videos, **options: calls.append(list(videos)) or add(identity, videos, **options))

    restarted = Store(path)
    with closing(restarted.conn):
        restarted.conn.execute('PRAGMA synchronous=OFF')
        restarted.init_schema()
        assert restarted.youtube.reconcile_mirror(playlist, {}) == 'waiting_for_account'
        assert restarted.playlists.device_playlist(playlist) == saved
        assert settle_mirror(restarted.youtube, playlist, {account: remote}) == 'confirmed'
        assert restarted.playlists.device_playlist(playlist) == saved
        assert restarted.youtube.mirror_state(playlist)['mirror_attempt'] is None
        assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']] == ['two', 'three']
        assert remote.creations == 1 and calls == [['one', 'two'], ['two', 'three']]


@pytest.mark.parametrize('generated', [False, True])
@pytest.mark.parametrize('acknowledgement', ['STATUS_SUCCEEDED', {'status': 'STATUS_SUCCEEDED'}])
@pytest.mark.parametrize('remote_type', [MirrorClient, FullySubstitutingMirror])
def test_extension_addition_needs_no_backend_receipt_after_restart(
        store, tmp_path, monkeypatch, generated, acknowledgement, remote_type):
    from yt_playlist.core import sqlite as sqlite3
    from contextlib import closing
    from yt_playlist.composition.store import Store

    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.create_device_playlist('Songs', [_video(store, 'one')],
        account_id=account, generated=generated)
    remote = remote_type()
    assert settle_mirror(store.youtube, playlist, {account: remote}) == 'confirmed'
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append',
        added=[_video(store, 'two')])
    saved = store.playlists.device_playlist(playlist)
    read = remote.get_playlist
    stale = read('PL_MIRROR_1')
    add = remote.add_playlist_items
    calls = []

    def acknowledged(identity, videos, **options):
        calls.append(list(videos))
        add(identity, videos, **options)
        return acknowledgement

    monkeypatch.setattr(remote, 'add_playlist_items', acknowledged)
    monkeypatch.setattr(remote, 'get_playlist', lambda *_args, **_options: deepcopy(stale))
    assert store.youtube.reconcile_mirror(playlist, {account: remote}) == 'pending_update'
    assert calls == [['two']]
    assert 'appended' not in store.youtube.mirror_state(playlist)['mirror_attempt']
    path = tmp_path / 'restart.db'
    with closing(sqlite3.connect(path)) as snapshot:
        store.conn.backup(snapshot)
    import shutil
    from yt_playlist.core import file_paths
    from yt_playlist.repos.state_document_files import PLAYBACK
    shutil.copytree(PLAYBACK.directory(store.conn),
                    file_paths.root_for_database(path, None, 'playback-documents'),
                    dirs_exist_ok=True)

    restarted = Store(path)
    with closing(restarted.conn):
        restarted.conn.execute('PRAGMA synchronous=OFF')
        restarted.init_schema()
        assert restarted.youtube.reconcile_mirror(playlist, {}) == 'waiting_for_account'
        assert restarted.youtube.reconcile_mirror(playlist, {account: remote}) == 'pending_update'
        assert calls == [['two']]
        assert restarted.playlists.device_playlist(playlist) == saved
        monkeypatch.setattr(remote, 'get_playlist', read)
        assert settle_mirror(restarted.youtube, playlist, {account: remote}) == 'confirmed'
        assert calls == [['two']]
        assert [row['videoId'] for row in remote.playlists['PL_MIRROR_1']['tracks']] == ['one', 'two']
        assert restarted.youtube.mirror_state(playlist)['mirror_attempt'] is None
        assert restarted.youtube.playback_plan(playlist)['kind'] == 'provider'


def test_accepted_append_retains_progress_when_local_order_changes_during_write(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.create_device_playlist('Mix Tape',
        [_video(store, 'one'), _video(store, 'two')], account_id=account, generated=True)
    remote = MirrorClient()
    read, add = remote.get_playlist, remote.add_playlist_items
    calls = []
    visible = False

    def edit_during_append(identity, videos, **options):
        calls.append(list(videos))
        result = add(identity, videos, **options)
        if len(calls) == 1:
            saved = store.playlists.device_playlist(playlist)
            store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                occurrence=saved['entries'][0]['id'])
            saved = store.playlists.device_playlist(playlist)
            store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append',
                added=[_video(store, 'three')])
        return result

    def delayed_read(identity, **options):
        detail = read(identity, **options)
        return detail if visible else {**detail, 'tracks': [], 'trackCount': 0}

    monkeypatch.setattr(remote, 'add_playlist_items', edit_during_append)
    monkeypatch.setattr(remote, 'get_playlist', delayed_read)
    assert store.youtube.reconcile_mirror(playlist, {account: remote}) == 'pending_update'
    attempt = store.youtube.mirror_state(playlist)['mirror_attempt']
    assert 'appended' not in attempt
    assert store.youtube.reconcile_mirror(playlist, {account: remote}) == 'pending_update'
    assert 'appended' not in store.youtube.mirror_state(playlist)['mirror_attempt']
    assert calls == [['one', 'two'], ['three']]

    visible = True
    assert settle_mirror(store.youtube, playlist, {account: remote}) == 'confirmed'
    assert calls == [['one', 'two'], ['three']]
    assert [row['videoId'] for row in read('PL_MIRROR_1')['tracks']] == ['two', 'three']
    assert [row['primary_video_id'] for row in store.playlists.device_playlist(playlist)['entries']] == ['two', 'three']
    assert store.youtube.mirror_state(playlist)['mirror_attempt'] is None


@pytest.mark.parametrize('rejected', [False, True])
def test_accepted_batch_survives_a_later_failed_batch(store, monkeypatch, rejected):
    account = store.accounts.upsert_account('main', None, True)
    videos = [f'song-{index}' for index in range(101)]
    playlist = store.playlists.create_device_playlist('Mix Tape',
        [_video(store, video) for video in videos], account_id=account, generated=True)
    remote = MirrorClient()
    read, add = remote.get_playlist, remote.add_playlist_items
    visible = False
    calls = []

    def fail_second_batch(identity, batch, **options):
        calls.append(list(batch))
        if len(calls) == 2:
            if rejected:
                return {'status': 'STATUS_FAILED'}
            raise OSError('second batch did not reach the provider')
        return add(identity, batch, **options)

    def delayed_read(identity, **options):
        detail = read(identity, **options)
        return detail if visible else {**detail, 'tracks': [], 'trackCount': 0}

    monkeypatch.setattr(remote, 'add_playlist_items', fail_second_batch)
    monkeypatch.setattr(remote, 'get_playlist', delayed_read)
    assert store.youtube.reconcile_mirror(playlist, {account: remote}) == 'pending_update'
    assert 'appended' not in store.youtube.mirror_state(playlist)['mirror_attempt']
    assert [row['videoId'] for row in read('PL_MIRROR_1')['tracks']] == videos[:100]
    assert store.youtube.reconcile_mirror(playlist, {account: remote}) == 'pending_update'
    assert calls == [videos[:100], videos[100:], videos[100:]]
    visible = True
    assert settle_mirror(store.youtube, playlist, {account: remote}) == 'confirmed'
    assert calls == [videos[:100], videos[100:], videos[100:]]
    assert [row['videoId'] for row in read('PL_MIRROR_1')['tracks']] == videos
    assert store.youtube.mirror_state(playlist)['mirror_attempt'] is None


@pytest.mark.parametrize('replacement,seconds,equivalent', [
    ('Afterglow (Kasablanca VIP Remix)', 300, True),
    ('Afterglow (Kasblanca VIP Remix)', 299, True),
    ('Afterglow (Radio Edit)', 299, False),
    ('Afterglow (Kasablanca VIP Remix)', 420, False),
    ('Afterglow (Kasablanca VIP Remix)', None, False),
])
def test_playlist_upload_replacement_needs_recording_evidence(store, replacement, seconds, equivalent):
    account = store.accounts.upsert_account('main', None, True)
    source = store.tracks.upsert_track('original', 'Afterglow (Kasablanca VIP Remix)', 'Bob Moses',
                                       duration_s=299, available=True)
    recording = store.tracks.recording_for_source('original')
    entry = (source, recording, None)
    playlist = store.playlists.create_device_playlist('Songs', [entry, _video(store, 'other'), entry],
                                                      account_id=account)
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    remote = client.playlists['PL_MIRROR_1']['tracks']
    remote[0].update(videoId='alternate', title=replacement, artists=[{'name': 'Bob Moses'}],
                     duration_seconds=seconds, setVideoId='replacement-row')
    writes = client.writes
    result = store.youtube.reconcile_mirror(playlist, {account: client})
    assert client.writes == writes
    if not equivalent:
        assert result == 'imported'
        assert store.tracks.recording_for_source('alternate') != recording
        return
    assert result == 'confirmed'
    assert store.tracks.recording_for_source('alternate') == recording
    state = store.youtube.mirror_state(playlist)
    assert [row['video_id'] for row in state['entries']] == ['original', 'other', 'original']
    assert [row['video_id'] for row in state['mirror_baseline']['items']] == ['alternate', 'other', 'original']
    assert state['mirror_baseline']['items'][0]['handle'] == 'replacement-row'
    assert store.youtube.playback_plan(playlist)['first_video_id'] == 'alternate'
    assert store.youtube.occurrence_playback_context(playlist, state['entries'][0]['id'], 'original')['index'] == 0
    assert store.youtube.publish_membership(playlist, {account: client})
    assert store.youtube.mirror_state(playlist)['mirror_attempt'] is None
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert client.writes == writes

    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append', added=[_video(store, 'next')])
    assert store.youtube.publish_membership(playlist, {account: client})
    added = store.playlists.device_playlist(playlist)['entries'][-1]
    context = store.youtube.occurrence_playback_context
    assert context(playlist, added['id'], 'next', allow_pending_append=True)['index'] == 3
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert [row['videoId'] for row in remote] == ['alternate', 'other', 'original', 'next']


@pytest.mark.parametrize('status,prior_genre', [
    ('no_match', False), ('retry', False), ('found', False), ('retry', True),
])
def test_replacement_preserves_provider_outcome_without_rewriting_playlist(store, status, prior_genre):
    account = store.accounts.upsert_account('main', None, True)
    title = 'Afterglow (Kasablanca VIP Remix)'
    source = store.tracks.upsert_track('original', title, 'Bob Moses', duration_s=299, available=True)
    recording = store.tracks.recording_for_source('original')
    playlist = store.playlists.create_device_playlist('Songs', [(source, recording, None)], account_id=account)
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    writes = client.writes
    alternate = store.tracks.upsert_track('alternate', 'Afterglow (Kasblanca VIP Remix)', 'Bob Moses',
                                          duration_s=299, available=True)
    previous = store.tracks.catalog_subject(alternate)
    assert previous['recording_id'] != recording
    fields = {'genre': 'House'} if status == 'found' else {}
    enrichment = store.enrichment_state
    if prior_genre:
        enrichment.record_enrichment_attempt(previous['identity_key'], 'deezer', {'genre': 'House'},
                                             video_id='alternate')
    enrichment.record_enrichment_attempt(previous['identity_key'], 'deezer', fields,
                                         video_id='alternate', retry=status == 'retry',
                                         error='temporary failure' if status == 'retry' else '')
    before = enrichment.enrichment_provider_state(previous['recording_id'])['deezer']
    assert before['status'] == status
    assert before['fields'] == ({'genre': 'House'} if prior_genre else fields)
    client.playlists['PL_MIRROR_1']['tracks'][0].update(
        videoId='alternate', title=title, artists=[{'name': 'Bob Moses'}],
        duration_seconds=299, setVideoId='replacement-row')
    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'confirmed'
    assert store.tracks.recording_for_source('alternate') == recording
    assert client.writes == writes
    assert enrichment.enrichment_provider_state(recording)['deezer'] == {**before, 'recording_id': recording}


@pytest.mark.parametrize('catalog_title', [None, 'Afterglow (Radio Edit)'])
def test_playable_substitute_respects_saved_id_and_catalog_evidence(store, catalog_title):
    account = store.accounts.upsert_account('main', None, True)
    source = store.tracks.upsert_track('original', 'Afterglow (Extended Mix)', 'Bob Moses',
                                       duration_s=299, available=True)
    recording = store.tracks.recording_for_source('original')
    playlist = store.playlists.create_device_playlist('Songs', [(source, recording, None)], account_id=account)
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    if catalog_title:
        store.tracks.upsert_track('playable', catalog_title, 'Bob Moses', duration_s=299, available=True)
    remote = client.playlists['PL_MIRROR_1']['tracks']
    remote[0].update(videoId='playable', playlistVideoId='original', title='Afterglow (Extended Mix)',
                     artists=[{'name': 'Bob Moses'}], duration_seconds=299)
    writes = client.writes
    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'confirmed'
    assert (store.tracks.recording_for_source('playable') == recording) == (catalog_title is None)
    assert store.youtube.playback_plan(playlist)['first_video_id'] == 'original'
    assert client.writes == writes


@pytest.mark.parametrize('remote_type', [SubstitutingMirror, FullySubstitutingMirror])
def test_substituted_music_video_does_not_rewrite_or_conflict_with_saved_playlist(store, remote_type):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'original', 'other', 'original')
    client = remote_type()
    saved = store.playlists.device_playlist(playlist)
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert client.creations == 1 and client.writes == 2
    assert [track['videoId'] for track in client.playlists['PL_MIRROR_1']['tracks']] == [
        'original', 'other', 'original']
    assert store.youtube.playback_plan(playlist)['kind'] == 'provider'
    assert store.playlists.device_playlist(playlist) == saved
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert client.creations == 1 and client.writes == 2


@pytest.mark.parametrize('remote_type', [SubstitutingMirror, FullySubstitutingMirror])
def test_previously_conflicted_mirror_recovers_by_readback_without_repeating_the_write(store, remote_type):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'original', 'other')
    client = remote_type()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    state = store.youtube.mirror_state(playlist)
    # Match the installed incident: creation was confirmed empty, the append
    # landed, then an early readback was persisted as interrupted_update.
    baseline = state['mirror_baseline']
    baseline['items'] = []
    assert store.youtube.repository.confirm_mirror(playlist, baseline)
    assert store.youtube.repository.set_mirror_attempt(playlist, state['local_revision'],
        {'kind': 'conflict', 'reason': 'interrupted_update', 'observed_at': 1})
    assert store.youtube.playback_plan(playlist)['kind'] == 'local'
    writes = client.writes
    assert store.youtube.reconcile_mirror(playlist, {account: client}, observe_only=True) == 'confirmed'
    assert store.youtube.playback_plan(playlist)['kind'] == 'provider'
    assert client.writes == writes and client.creations == 1


@pytest.mark.parametrize('lost_acknowledgement', [False, True])
def test_spotify_playlist_creation_confirms_substitutions_without_rewriting_sources(
        store, lost_acknowledgement):
    from tests.test_spotify_playlist_order import transfer_prepared_playlist
    from yt_playlist.library.spotify_library import commands

    account = store.accounts.upsert_account('main', None, True)
    client = FullySubstitutingMirror()
    client.fail_after_add = lost_acknowledgement
    tracks = [{'title': 'Ties', 'artist': 'Zoo Brazil', 'uri': f'spotify:track:{index}'}
              for index in range(2)]
    playlist = {'name': 'Stay Calm', 'tracks': tracks, 'resolution': [
        {'status': 'matched', 'match': {'videoId': '6skzbCSIu0E', 'title': 'Ties',
                                      'artists': [{'name': 'Zoo Brazil'}]}}
        for _ in tracks]}
    importer = commands(store)
    # The extension first ensures membership without failing the import call.
    # Historical repeated occurrences finish on a later observation.
    remote_id, _, resumed = transfer_prepared_playlist(importer, client, account, playlist, 'substitution', 100)
    assert remote_id == 'PL_MIRROR_1' and not resumed
    receipt = store.settings.spotify_transfer_receipts(account)['substitution']
    assert receipt['complete'] and receipt['order_verified']
    assert settle_mirror(store.youtube, receipt['local_playlist_id'], {account: client}) == 'confirmed'
    assert receipt['source_video_ids'] == ['6skzbCSIu0E'] * 2
    saved = store.playlists.device_playlist(receipt['local_playlist_id'])
    assert [row['primary_video_id'] for row in saved['entries']] == ['6skzbCSIu0E'] * 2
    assert transfer_prepared_playlist(importer, client, account, playlist, 'substitution', 101)[2]
    assert store.playlists.device_playlist(receipt['local_playlist_id']) == saved
    assert client.creations == 1 and client.writes == 2


def test_an_unrelated_video_cannot_satisfy_an_acknowledged_append(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'original')
    client = FullySubstitutingMirror()
    read = client.get_playlist
    visible = False

    def delayed(identity, **options):
        detail = read(identity, **options)
        return detail if visible else {**detail, 'tracks': [], 'trackCount': 0}

    monkeypatch.setattr(client, 'get_playlist', delayed)
    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'pending_update'
    saved = store.playlists.device_playlist(playlist)
    # The occurrence handle and position stay the same, but the provider now
    # identifies a different saved video. Neither position nor a common playable
    # substitute is evidence that the acknowledged original has arrived.
    client.playlists['PL_MIRROR_1']['tracks'][0]['videoId'] = 'unrelated'
    visible = True
    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'conflict'
    assert client.creations == client.writes == 1
    assert store.playlists.device_playlist(playlist) == saved


def test_generated_queue_confirmation_preserves_a_newer_local_playlist_edit(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.create_device_playlist('Radio',
        [_video(store, video) for video in ('one', 'two', 'three')], account_id=account, generated=True)
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    read = client.get_playlist
    edited = None

    def read_before_local_edit(identity, limit=None):
        nonlocal edited
        detail = read(identity, limit=limit)
        if edited is None:
            saved = store.playlists.device_playlist(playlist)
            store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                                                 occurrence=saved['entries'][1]['id'])
            edited = store.playlists.device_playlist(playlist)
        return detail

    monkeypatch.setattr(client, 'get_playlist', read_before_local_edit)
    # A complete provider read can finish after a newer saved edit. It must
    # preserve that edit, then project the current saved queue on the next turn.
    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'changed'
    assert store.playlists.device_playlist(playlist) == edited
    assert [entry['video_id'] for entry in store.youtube.mirror_state(playlist)['entries']] == [
        'one', 'three']
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert [track['videoId'] for track in client.playlists['PL_MIRROR_1']['tracks']] == ['one', 'three']
    assert store.playlists.device_playlist(playlist) == edited
    assert client.creations == 1


def test_generated_queue_attachment_keeps_an_edit_made_during_provider_creation(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.create_device_playlist('Radio',
        [_video(store, video) for video in ('one', 'two')], account_id=account, generated=True)
    original = store.playlists.device_playlist(playlist)
    client = MirrorClient()
    create = client.create_playlist

    def create_before_local_edit(title, description, *, video_ids=None):
        remote = create(title, description, video_ids=video_ids)
        store.playlists.edit_device_playlist(playlist, original['content_hash'], 'append',
                                             added=[_video(store, 'three')])
        return remote

    monkeypatch.setattr(client, 'create_playlist', create_before_local_edit)
    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'pending_update'
    edited = store.playlists.device_playlist(playlist)
    assert edited['entries'][:2] == original['entries']
    assert len(edited['entries']) == 3
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert store.playlists.device_playlist(playlist) == edited
    assert [track['videoId'] for track in client.playlists['PL_MIRROR_1']['tracks']] == ['one', 'two', 'three']
    assert client.creations == 1


def test_combining_playlists_keeps_repeats_from_the_contributing_source(store):
    from yt_playlist.library.playlist_creation import copy_into_playlist, copy_playlist

    account = store.accounts.upsert_account('main', None, True)
    first = store.playlists.create_device_playlist('First', [
        _video(store, 'one'), _video(store, 'one'), _video(store, 'two')], account_id=account)
    second = _playlist(store, account, 'one', 'three')
    target = _playlist(store, account, 'four')

    combined = copy_playlist(store, [first, second], 'Combined', None, 10)['db_pid']
    assert [entry['video_id'] for entry in store.youtube.mirror_state(combined)['entries']] == [
        'one', 'one', 'two', 'three']
    copy_into_playlist(store, [first, second], target, None, 10)
    assert [entry['video_id'] for entry in store.youtube.mirror_state(target)['entries']] == [
        'four', 'one', 'one', 'two', 'three']


def test_saved_entry_identity_agrees_across_readers_and_copies(store, tmp_path):
    from yt_playlist.library.playlist_creation import copy_into_playlist, copy_playlist
    from yt_playlist.repos import catalog_keys
    from yt_playlist.repos.music_api import MusicAPIRepo

    account = store.accounts.upsert_account('main', None, True)
    local, placeholder, reference = _local(store, tmp_path)
    _, identified, _ = _video(store, 'identified')
    _, redirected, _ = _video(store, 'redirected')
    saved_entry = (local, placeholder, reference)
    source = store.playlists.create_device_playlist('Saved local', [saved_entry, saved_entry], account_id=account)
    repository = MusicAPIRepo(store)

    def assert_readers_agree(recording):
        saved = store.playlists.device_playlist(source)['entries']
        playback = repository.members('playlist', source)
        copy_rows = repository.playlist_entries([source])
        choices = repository.member_sources('playlist', source)
        projected = store.youtube.mirror_state(source)['entries']
        assert len(saved) == len(playback) == len(copy_rows) == len(choices) == len(projected) == 2
        assert [row['recording_id'] for row in saved] == [recording, recording]
        assert [row['recording_id'] for row in playback] == [recording, recording]
        assert [row['recording_id'] for row in copy_rows] == [recording, recording]
        assert [row['recording_id'] for row in choices] == [recording, recording]
        assert [row['recording_id'] for row in projected] == [recording, recording]
        assert saved[0]['id'] != saved[1]['id']

    assert_readers_agree(placeholder)
    # Identification changes the file's recording, while its saved occurrence
    # still names the placeholder and keeps its saved source identity.
    with store.conn:
        store.conn.execute('UPDATE track_sources SET recording_id=? WHERE id=?', (identified, local))
    assert_readers_agree(identified)
    with store.conn:
        catalog_keys.redirect(store.conn, identified, redirected, 'fixture', 'identified recording merged')
    assert_readers_agree(redirected)

    copied = copy_playlist(store, [source], 'Copy', None, 10)['db_pid']
    target = _playlist(store, account, 'other')
    assert copy_into_playlist(store, [source], target, None, 10)['added'] == 2
    for playlist in (copied, target):
        entries = store.playlists.device_playlist(playlist)['entries'][-2:]
        assert [(row['recording_id'], row['track_source_id'], row['recording_reference'])
                for row in entries] == [(redirected, local, reference)] * 2
        assert entries[0]['id'] != entries[1]['id']


def test_conflicting_youtube_edit_preserves_unmatched_local_song(store, tmp_path):
    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.create_device_playlist('Songs', [
        _video(store, 'one'), _local(store, tmp_path),
        _video(store, 'two')], account_id=account)
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    remote = store.playlists.get_playlist(playlist).provider_playlist_id
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                                         occurrence=saved['entries'][2]['id'])
    client.playlists[remote]['tracks'].append(client._track('three'))

    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'conflict'
    writes = client.writes
    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'conflict'
    assert client.writes == writes
    assert [entry['video_id'] for entry in store.youtube.mirror_state(playlist)['entries']] == [
        'one', None]
    assert store.youtube.playback_plan(playlist)['kind'] == 'local'


def test_cross_account_copy_grooms_rejected_exact_track_into_same_mirror(store):
    from yt_playlist.library.playlist_commands import copy_or_move_playlist
    from tests.conftest import FakeClient

    source_account = store.accounts.upsert_account('source', None, True)
    target_account = store.accounts.upsert_account('target', None, False)
    source = _playlist(store, source_account, 'one', 'two')

    class RejectSecond(MirrorClient):
        reject = True

        def add_playlist_items(self, identity, videos, *, duplicates=False):
            accepted = [video for video in videos if not (self.reject and video == 'two')]
            if accepted:
                super().add_playlist_items(identity, accepted, duplicates=duplicates)
            return {'status': 'STATUS_FAILED' if len(accepted) != len(videos) else 'STATUS_SUCCEEDED'}

    client = RejectSecond()
    receipt = copy_or_move_playlist(store, source, target_account, FakeClient(), client, 10)
    copied = store.playlists.get_playlist_for_account(target_account, 'PL_MIRROR_1')
    assert receipt['skipped'] == 1
    assert [entry['video_id'] for entry in store.youtube.mirror_state(copied.id)['entries']] == [
        'one', 'two']
    assert store.youtube.playback_plan(copied.id)['kind'] == 'local'

    client.reject = False
    assert settle_mirror(store.youtube, copied.id, {target_account: client}) == 'confirmed'
    assert [item['videoId'] for item in client.get_playlist('PL_MIRROR_1')['tracks']] == ['one', 'two']
    assert store.youtube.playback_plan(copied.id) == {
        'kind': 'provider', 'provider_id': 'PL_MIRROR_1', 'first_video_id': 'one'}


def test_zero_projection_never_creates_empty_mirror_and_first_video_creates_one(store, tmp_path):
    account = store.accounts.upsert_account('main', None, True)
    item = _video(store, 'one')
    playlist = store.playlists.create_device_playlist('Songs', [_local(store, tmp_path)], account_id=account)
    client = MirrorClient()

    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'local_only'
    assert client.creations == 0
    assert store.youtube.playback_plan(playlist)['kind'] == 'local'

    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                                         occurrence=saved['entries'][0]['id'])
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append', added=[item])
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert client.creations == 1
    assert store.youtube.playback_plan(playlist)['kind'] == 'provider'


def test_lost_create_acknowledgement_adopts_one_mirror_after_restart(store):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one')
    client = MirrorClient()
    client.fail_after_create = True

    try:
        store.youtube.reconcile_mirror(playlist, {account: client})
    except OSError:
        pass
    else:
        raise AssertionError('The simulated acknowledgement must be lost')
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert client.creations == 1
    assert [track['videoId'] for track in client.playlists['PL_MIRROR_1']['tracks']] == ['one']


def test_new_mirror_survives_a_temporarily_missing_provider_read(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one', 'two')
    client = MirrorClient()
    original = client.get_playlist
    missing_reads = 1

    def temporarily_missing(identity, limit=None, **options):
        nonlocal missing_reads
        if missing_reads:
            missing_reads -= 1
            error = OSError('new playlist is not readable yet')
            error.response = SimpleNamespace(status_code=404)
            raise error
        return original(identity, limit=limit, **options)

    monkeypatch.setattr(client, 'get_playlist', temporarily_missing)
    store.youtube.reconcile_mirror(playlist, {account: client})

    assert client.creations == 1
    assert store.playlists.get_playlist(playlist).provider_playlist_id == 'PL_MIRROR_1'
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert client.creations == 1
    assert [track['videoId'] for track in client.playlists['PL_MIRROR_1']['tracks']] == ['one', 'two']


def test_definitive_create_rejection_can_retry_when_account_returns(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one')
    client = MirrorClient()
    create = client.create_playlist

    def rejected(*_args):
        error = OSError('account unavailable')
        error.response = SimpleNamespace(status_code=401)
        raise error

    monkeypatch.setattr(client, 'create_playlist', rejected)
    try:
        store.youtube.reconcile_mirror(playlist, {account: client})
    except OSError:
        pass
    else:
        raise AssertionError('The provider must reject this create')
    assert store.youtube.mirror_state(playlist)['mirror_attempt'] is None
    monkeypatch.setattr(client, 'create_playlist', create)
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert client.creations == 1


def test_lost_update_acknowledgement_uses_readback(store):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one')
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append',
                                         added=[_video(store, 'two')])
    client.fail_after_add = True

    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    writes = client.writes
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert client.writes == writes
    assert [track['videoId'] for track in client.playlists['PL_MIRROR_1']['tracks']] == ['one', 'two']


def test_account_outage_keeps_local_playlist_and_reconciles_on_return(store):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one')
    client = MirrorClient()
    assert store.youtube.reconcile_mirror(playlist, {}) == 'waiting_for_account'
    assert store.youtube.playback_plan(playlist)['kind'] == 'local'
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'


def test_playlist_created_before_first_account_gains_a_mirror_without_losing_local_playlist(store):
    playlist = _playlist(store, None, 'one')
    assert store.youtube.reconcile_mirror(playlist, {}) == 'waiting_for_account'
    assert store.youtube.playback_plan(playlist)['kind'] == 'local'

    account = store.accounts.upsert_account('main', None, True)
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert store.playlists.get_playlist(playlist).account_id == account
    assert [item['videoId'] for item in client.playlists['PL_MIRROR_1']['tracks']] == ['one']
    assert [item['video_id'] for item in store.youtube.mirror_state(playlist)['entries']] == ['one']



def test_remote_title_change_is_imported_without_overwriting_it(store):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one')
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    client.playlists['PL_MIRROR_1']['title'] = 'Changed on YouTube'
    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'imported'
    assert store.playlists.get_playlist(playlist).title == 'Changed on YouTube'
    assert client.writes == 1


def test_removed_app_mirror_keeps_local_order_and_can_be_recreated(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one', 'two')
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    original = client.get_playlist
    del client.playlists['PL_MIRROR_1']

    def missing(identity, limit=None, **options):
        if identity == 'PL_MIRROR_1':
            error = OSError('playlist removed')
            error.response = SimpleNamespace(status_code=404)
            raise error
        return original(identity, limit=limit, **options)

    monkeypatch.setattr(client, 'get_playlist', missing)
    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'remote_removed'
    assert store.youtube.playback_plan(playlist)['kind'] == 'local'
    assert [item['video_id'] for item in store.youtube.mirror_state(playlist)['entries']] == [
        'one', 'two']
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert client.creations == 2
    assert [item['videoId'] for item in client.playlists['PL_MIRROR_2']['tracks']] == ['one', 'two']


def test_confirmed_mirror_survives_one_temporary_provider_404(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one', 'two')
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    original = client.get_playlist
    missing_reads = 1

    def temporarily_missing(identity, limit=None, **options):
        nonlocal missing_reads
        if missing_reads:
            missing_reads -= 1
            error = OSError('playlist temporarily unavailable')
            error.response = SimpleNamespace(status_code=404)
            raise error
        return original(identity, limit=limit, **options)

    monkeypatch.setattr(client, 'get_playlist', temporarily_missing)
    assert store.youtube.reconcile_mirror(playlist, {account: client}) != 'remote_removed'
    assert store.playlists.get_playlist(playlist).provider_playlist_id == 'PL_MIRROR_1'
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert client.creations == 1


def test_confirmed_mirror_survives_missing_listing_when_second_read_finds_it(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one')
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    original = client.get_playlist
    reads = 0

    def temporarily_missing(identity, limit=None, **options):
        nonlocal reads
        reads += 1
        if reads == 1:
            error = OSError('playlist temporarily unavailable')
            error.response = SimpleNamespace(status_code=404)
            raise error
        return original(identity, limit=limit, **options)

    monkeypatch.setattr(client, 'get_playlist', temporarily_missing)
    monkeypatch.setattr(client, 'get_library_playlists', lambda limit=None: [])
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    assert reads == 2
    assert store.playlists.get_playlist(playlist).provider_playlist_id == 'PL_MIRROR_1'
    assert client.creations == 1


def test_last_mirrorable_entry_retires_only_after_checking_remote_edits(store, tmp_path):
    account = store.accounts.upsert_account('main', None, True)
    source = _video(store, 'one')
    playlist = store.playlists.create_device_playlist('Songs', [source], account_id=account)
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'

    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                                         occurrence=saved['entries'][0]['id'])
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append',
                                         added=[_local(store, tmp_path)])
    client.playlists['PL_MIRROR_1']['tracks'].append(client._track('added-on-youtube'))

    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'conflict'
    assert 'PL_MIRROR_1' in client.playlists
    assert client.writes == 1


def test_last_mirrorable_entry_retires_an_unchanged_app_mirror(store, tmp_path):
    account = store.accounts.upsert_account('main', None, True)
    source = _video(store, 'one')
    playlist = store.playlists.create_device_playlist('Songs', [source], account_id=account)
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                                         occurrence=saved['entries'][0]['id'])
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append',
                                         added=[_local(store, tmp_path)])

    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'retired'
    assert client.playlists == {}
    assert store.youtube.mirror_state(playlist)['provider_playlist_id'] is None
    assert store.youtube.playback_plan(playlist)['kind'] == 'local'


def test_retirement_keeps_link_when_delete_read_is_temporarily_missing(store, tmp_path, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.create_device_playlist('Songs', [_video(store, 'one')],
                                                     account_id=account)
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                                         occurrence=saved['entries'][0]['id'])
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append',
                                         added=[_local(store, tmp_path)])

    original_get = client.get_playlist
    after_delete = False
    missing_once = False

    def delayed_delete(identity):
        nonlocal after_delete
        # The provider accepted the request but still lists the playlist.
        after_delete = True
        return 'STATUS_SUCCEEDED'

    def temporary_404(identity, limit=None, **options):
        nonlocal missing_once
        if after_delete and not missing_once:
            missing_once = True
            error = OSError('temporary playlist lookup miss')
            error.response = SimpleNamespace(status_code=404)
            raise error
        return original_get(identity, limit=limit, **options)

    monkeypatch.setattr(client, 'delete_playlist', delayed_delete)
    monkeypatch.setattr(client, 'get_playlist', temporary_404)

    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'pending_retirement'
    assert store.youtube.mirror_state(playlist)['provider_playlist_id'] == 'PL_MIRROR_1'
    assert 'PL_MIRROR_1' in client.playlists


def test_remote_order_and_addition_join_local_playlist_without_losing_local_only_gap(store, tmp_path):
    account = store.accounts.upsert_account('main', None, True)
    one, three = (_video(store, video) for video in ('one', 'three'))
    playlist = store.playlists.create_device_playlist('Songs', [one, _local(store, tmp_path), three],
                                                      account_id=account)
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    remote = client.playlists['PL_MIRROR_1']['tracks']
    remote.insert(0, remote.pop())
    discovered = client._track('new')
    discovered.update(artists=[{'name': 'Artist', 'id': 'UC-artist'}],
                      album={'name': 'Album', 'id': 'MPRE-release'},
                      video_type='MUSIC_VIDEO_TYPE_ATV')
    remote.insert(1, discovered)

    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'imported'
    assert [item['video_id'] for item in store.youtube.mirror_state(playlist)['entries']] == [
        'three', 'new', 'one', None]
    assert store.youtube.playback_plan(playlist)['kind'] == 'local'
    source = store.conn.execute(
        'SELECT artist_browse_id,album_browse_id,video_type FROM track_sources WHERE video_id=?',
        ('new',)).fetchone()
    assert tuple(source) == ('UC-artist', 'MPRE-release', 'MUSIC_VIDEO_TYPE_ATV')


def test_confirmed_remote_edit_keeps_unmatched_local_song(store, tmp_path):
    account = store.accounts.upsert_account('main', None, True)
    one, two = (_video(store, video) for video in ('one', 'two'))
    playlist = store.playlists.create_device_playlist('Songs', [one, _local(store, tmp_path), two],
                                                      account_id=account)
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    remote = client.playlists['PL_MIRROR_1']['tracks']
    remote.pop(0)
    store.youtube.accept_confirmed_remote_edit(playlist, client.get_playlist('PL_MIRROR_1'))

    state = store.youtube.mirror_state(playlist)
    assert [item['source_type'] for item in state['entries']] == ['local', 'youtube']
    assert [item['video_id'] for item in state['entries']] == [None, 'two']
    assert [item['video_id'] for item in state['mirror_baseline']['items']] == ['two']


@pytest.mark.parametrize('entrypoint', ['mirror', 'confirmed_edit'])
@pytest.mark.parametrize('metadata', ['raw', 'normalized', 'unknown', 'corrected'])
def test_remote_ingestion_retains_source_evidence(store, entrypoint, metadata):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one', 'two')
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    remote = client.playlists['PL_MIRROR_1']['tracks']
    track = client._track('new-video')
    if metadata != 'unknown':
        track.update(artists=[{'name': 'Artist', 'id': 'UC-artist'}, {'name': 'Guest', 'id': 'UC-guest'}],
                     album={'name': 'Album', 'id': 'MPRE-release'}, duration_seconds=200,
                     isAvailable=True, videoType='MUSIC_VIDEO_TYPE_ATV')
    if metadata == 'normalized':
        from yt_playlist.util.music_catalog import song

        track = {**song(track), 'videoId': track['videoId'], 'setVideoId': track['setVideoId']}
    if metadata == 'corrected':
        source = store.tracks.upsert_track('new-video', 'new-video', 'Artist, Guest', library=False)
        store.metadata_choices.choose(source, 'album', 'Listener album')
        store.metadata_choices.choose(source, 'artist_browse_id', '')
    # YouTube can expose a different playback video alongside the actual
    # playlist occurrence. Import evidence under the occurrence's video ID.
    track.update(playlistVideoId='new-video', videoId='playback-alternative')
    remote.append(track)
    if entrypoint == 'confirmed_edit':
        store.youtube.accept_confirmed_remote_edit(playlist, client.get_playlist('PL_MIRROR_1'))
    else:
        assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'imported'

    state = store.youtube.mirror_state(playlist)
    assert [item['video_id'] for item in state['entries']] == ['one', 'two', 'new-video']
    assert not store.conn.execute('SELECT 1 FROM track_sources WHERE video_id=?', ('playback-alternative',)).fetchone()
    source = store.conn.execute('SELECT * FROM track_sources WHERE video_id=?', ('new-video',)).fetchone()
    if metadata == 'unknown':
        assert all(source[field] is None for field in (
            'artist_browse_id', 'album_browse_id', 'video_type', 'available', 'duration_s'))
    else:
        assert source['album_browse_id'] == 'MPRE-release'
        assert source['video_type'] == 'MUSIC_VIDEO_TYPE_ATV'
        assert source['available'] == 1
        assert source['duration_s'] == 200
        assert [tuple(row) for row in store.conn.execute('''SELECT c.credit,p.provider_id FROM entry_artists c
            JOIN artist_provider_ids p ON p.artist_id=c.artist_id AND p.provider='youtube'
            WHERE c.entry_id=? ORDER BY c.position''', (source['id'],))] == [('Artist', 'UC-artist'), ('Guest', 'UC-guest')]
        assert source['effective_artist_browse_id'] == ('' if metadata == 'corrected' else 'UC-artist')
        assert source['effective_album'] == ('Listener album' if metadata == 'corrected' else 'Album')


def test_missing_remote_handles_prevents_a_partial_rewrite(store):
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one', 'two')
    client = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                                         occurrence=saved['entries'][0]['id'])
    handle = client.playlists['PL_MIRROR_1']['tracks'][0].pop('setVideoId')
    writes = client.writes

    assert store.youtube.reconcile_mirror(playlist, {account: client}) == 'pending_handles'
    assert client.writes == writes
    client.playlists['PL_MIRROR_1']['tracks'][0]['setVideoId'] = handle
    assert settle_mirror(store.youtube, playlist, {account: client}) == 'confirmed'


def test_copy_into_playlist_does_not_claim_a_concurrent_edit_was_copied(store, monkeypatch):
    from yt_playlist.core.action_errors import ActionInputError
    from yt_playlist.library.playlist_creation import copy_into_playlist

    account = store.accounts.upsert_account('main', None, True)
    source = _playlist(store, account, 'copied-song')
    target = _playlist(store, account, 'original-song')
    original_edit = store.playlists.edit_device_playlist

    def edit_after_another_user_change(playlist_id, revision, action, **options):
        current = store.playlists.device_playlist(playlist_id)
        assert original_edit(playlist_id, current['content_hash'], 'append',
                             added=[_video(store, 'intervening-song')])
        return original_edit(playlist_id, revision, action, **options)

    monkeypatch.setattr(store.playlists, 'edit_device_playlist', edit_after_another_user_change)
    with pytest.raises(ActionInputError, match='The playlist changed'):
        copy_into_playlist(store, [source], target, None, 10)
    videos = [entry['video_id'] for entry in store.youtube.mirror_state(target)['entries']]
    assert 'intervening-song' in videos
    assert 'copied-song' not in videos
