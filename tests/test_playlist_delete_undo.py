"""Ordinary Delete/Undo keeps authoritative songs and their source choices."""
import json
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from tests.test_playlist_mirroring import MirrorClient, _local, _video, settle_mirror
from yt_playlist.core.playlist_backup_files import PlaylistBackupFiles
from yt_playlist.library import playlist_undo
from yt_playlist.controllers.youtube.playlist_deletion import (
    delete_saved_playlist, queued_playlist_deletions, run_playlist_delete)
from yt_playlist.web.app import create_app


FIELDS = ('recording_id', 'recording_reference', 'playback_source_policy', 'source_pin_id')


def _choices(store, playlist):
    return [tuple(entry[field] for field in FIELDS)
            for entry in store.playlists.device_playlist(playlist)['entries']]


@contextmanager
def _http(store, clients):
    # Exercise HTTP plus the explicit worker below, without lifespan starting
    # another deletion worker that races the test's controlled recovery steps.
    http = TestClient(create_app(store, lambda: clients, now_fn=lambda: 3.0,
                                 background_work=False),
                      base_url='http://127.0.0.1', follow_redirects=False)
    try:
        yield http
    finally:
        http.close()


def _mixed(store, tmp_path):
    account = store.accounts.upsert_account('main', None, True)
    local = _local(store, tmp_path)
    playlist = store.playlists.create_device_playlist('Saved songs', [
        _video(store, 'one'), (*local, 'local', local[0]), _video(store, 'two')],
        account_id=account, generated=True, now=1)
    scope = store.playlists.get_playlist(playlist).playlist_scope_id
    store.playlists.set_playlist_group(scope, 'Saved group')
    store.playlist_recipes.set_recipe(scope, {'model': 'test', 'facets': {}}, 1)
    provider = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: provider}) == 'confirmed'
    return account, playlist, provider


def _delete(http, store, playlist, clients):
    assert http.post('/playlists/delete', data={'ids': str(playlist)}).status_code == 200
    [action] = queued_playlist_deletions(store)
    run_playlist_delete(store, action, clients, 4)
    assert store.playlists.get_playlist(playlist) is None
    return action


@pytest.mark.parametrize('mirrored', [False, True])
def test_ordinary_delete_undo_restores_song_order_and_exact_choices(store, tmp_path, mirrored):
    if mirrored:
        account, playlist, provider = _mixed(store, tmp_path)
        clients = {account: provider}
    else:
        local = _local(store, tmp_path)
        playlist = store.playlists.create_device_playlist('Saved songs', [(*local, 'local', local[0])])
        clients = {}
    expected = _choices(store, playlist)
    with _http(store, clients) as http:
        if mirrored:
            action = _delete(http, store, playlist, clients)
        else:
            assert http.post('/playlists/delete', data={'ids': str(playlist)}).status_code == 200
            [action] = [item.id for item in store.actions.get_actions()]
            assert not queued_playlist_deletions(store)
        assert store.playlists.get_playlist(playlist) is None
        [backup] = store.conn.execute("SELECT file_status FROM collection_file_writes "
                                     "WHERE kind='playlist-backup'").fetchall()
        assert backup['file_status'] == 'ready'
        assert f'action="/undo/{action}"' in http.get('/actions').text
        assert http.post(f'/undo/{action}').status_code == 303
        assert store.actions.get_action(action).status == 'undone'
        [restored] = store.playlists.get_playlists()
        assert _choices(store, restored.id) == expected
        if mirrored:
            assert store.playlist_recipes.get_recipe(restored.playlist_scope_id)['model'] == 'test'
            assert store.playlists.get_playlist_groups()[restored.playlist_scope_id] == 'Saved group'
            assert store.playlists.playlist_provenance(restored.playlist_scope_id)['origin'] == 'tuneconsole'
            assert [track['videoId'] for track in provider.playlists[restored.provider_playlist_id]['tracks']] == [
                'one', 'two']
            assert settle_mirror(store.youtube, restored.id, clients) == 'confirmed'


def test_mixed_undo_keeps_unpublished_songs_and_remote_additions(store, tmp_path):
    account, playlist, provider = _mixed(store, tmp_path)
    before = store.playlists.device_playlist(playlist)
    unpublished = _video(store, 'not-published')
    store.playlists.edit_device_playlist(playlist, before['content_hash'], 'append', added=[unpublished])
    expected = _choices(store, playlist)
    remote = store.playlists.get_playlist(playlist).provider_playlist_id
    provider.playlists[remote]['tracks'].append(provider._track('added-on-youtube'))
    with _http(store, {account: provider}) as http:
        action = _delete(http, store, playlist, {account: provider})
        undo = json.loads(store.actions.get_action(action).undo_json)
        backup = PlaylistBackupFiles().load(undo['deletions'][0]['backup'])
        assert len(backup['local_playlist']['entries']) == 4
        assert [track['video_id'] for track in backup['tracks']] == ['one', 'two', 'added-on-youtube']
        assert http.post(f'/undo/{action}').status_code == 303
        assert store.actions.get_action(action).status == 'undone'
    [restored] = store.playlists.get_playlists()
    choices = _choices(store, restored.id)
    assert choices[:4] == expected
    assert len(choices) == 5
    assert [track['videoId'] for track in provider.playlists[restored.provider_playlist_id]['tracks']] == [
        'one', 'two', 'added-on-youtube']


@pytest.mark.parametrize('unavailable_at', ['before-delete', 'after-delete'])
def test_source_availability_changes_do_not_duplicate_saved_uploads(store, tmp_path, unavailable_at):
    account, playlist, provider = _mixed(store, tmp_path)
    expected = _choices(store, playlist)

    def unavailable():
        with store.conn:
            store.conn.execute("UPDATE track_sources SET available=0 WHERE video_id='one'")

    with _http(store, {account: provider}) as http:
        if unavailable_at == 'before-delete':
            unavailable()
        action = _delete(http, store, playlist, {account: provider})
        if unavailable_at == 'after-delete':
            unavailable()
        assert http.post(f'/undo/{action}').status_code == 303
        assert store.actions.get_action(action).status == 'undone'
    [restored] = store.playlists.get_playlists()
    assert _choices(store, restored.id) == expected


@pytest.mark.parametrize('failure', ['backup', 'action', 'edit', 'pending-mirror'])
def test_local_delete_does_not_lose_an_unprotected_playlist(store, tmp_path, monkeypatch, failure):
    local = _local(store, tmp_path)
    playlist = store.playlists.create_device_playlist('Saved songs', [(*local, 'local', local[0])])
    expected = _choices(store, playlist)

    def unavailable(*args, **kwargs):
        raise OSError('Injected storage failure')

    if failure == 'backup':
        monkeypatch.setattr(store.playlist_backups, 'capture', unavailable)
    elif failure == 'action':
        monkeypatch.setattr(store.actions, 'record_action', unavailable)
    elif failure == 'pending-mirror':
        state = store.youtube.mirror_state(playlist)
        store.youtube.repository.set_mirror_attempt(playlist, state['local_revision'],
            {'kind': 'create', 'marker': 'uncertain-create'})
    else:
        capture = store.playlist_backups.capture

        def changed(payload, **options):
            result = capture(payload, **options)
            saved = store.playlists.device_playlist(playlist)
            store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'settings', title='New title')
            return result

        monkeypatch.setattr(store.playlist_backups, 'capture', changed)
    with pytest.raises((OSError, ValueError)):
        delete_saved_playlist(store, playlist, 3)
    assert _choices(store, playlist) == expected
    assert store.actions.get_actions() == []
    if failure == 'edit':
        assert store.playlists.get_playlist(playlist).title == 'New title'


@pytest.mark.parametrize('failure', ['local-publication', 'completion'])
def test_mixed_undo_retry_preserves_single_restore_and_later_edits(store, tmp_path, monkeypatch, failure):
    account, playlist, provider = _mixed(store, tmp_path)
    clients = {account: provider}
    expected = _choices(store, playlist)
    with _http(store, clients) as http:
        action = _delete(http, store, playlist, clients)
    original = store.actions.finish_undo if failure == 'completion' else store.actions.save_undo_progress
    failed = False

    def interrupt(*args, **kwargs):
        nonlocal failed
        undo = args[1]
        steps = undo.get('recovery', {}).get('steps', [])
        if not failed and any(step.get('local_created_id') for step in steps):
            failed = True
            raise OSError('Injected completion failure')
        return original(*args, **kwargs)

    target = 'finish_undo' if failure == 'completion' else 'save_undo_progress'
    monkeypatch.setattr(store.actions, target, interrupt)
    with pytest.raises(ValueError, match='Undo incomplete'):
        playlist_undo.undo_action(store, action, clients, 5)
    assert store.actions.get_action(action).status == 'undo_failed'
    if failure == 'local-publication':
        assert store.playlists.get_playlists() == []
    else:
        [restored] = store.playlists.get_playlists()
        assert _choices(store, restored.id) == expected
        saved = store.playlists.device_playlist(restored.id)
        store.playlists.edit_device_playlist(restored.id, saved['content_hash'], 'settings', title='Later edit')
    playlist_undo.undo_action(store, action, clients, 6)
    assert store.actions.get_action(action).status == 'undone'
    [restored] = store.playlists.get_playlists()
    assert _choices(store, restored.id) == expected
    assert provider.creations == 2  # original plus exactly one recovered mirror
    if failure == 'completion':
        assert restored.title == 'Later edit'
