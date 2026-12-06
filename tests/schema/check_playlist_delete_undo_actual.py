"""Delete/Undo using actual recording/source rows in a private library snapshot."""
import json
from contextlib import closing

from tests.library_image.fixtures import managed_database, report_file
from tests.library_image.mixed_sources import recording_cases
from tests.test_playlist_delete_undo import _http
from tests.test_playlist_mirroring import MirrorClient
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.library.playlist_deletion import queued_playlist_deletions, run_playlist_delete


def test_actual_mixed_and_unmirrored_delete_undo(monkeypatch, tmp_path):
    path = managed_database()
    assert path is not None
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    restored_ids, evidence = [], []
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        controlled_audio = False
        try:
            recordings, sources = recording_cases(store)
        except AssertionError as exc:
            if str(exc) != 'Actual-library check requires playable local-only and YouTube-only recordings':
                raise
            # A valid library need not contain a playable local file. Register
            # explicit test audio only in this disposable library snapshot.
            from tests.test_local_source_storage import snapshot
            store.tracks.publish_local_music(snapshot(tmp_path), 1)
            controlled_audio = True
            recordings, sources = recording_cases(store)
        local, dual, youtube = recordings
        account = store.accounts.get_accounts()[0].id
        for mirrored in (False, True):
            selected = [(local, 'local'), (dual, 'local'), (dual, 'youtube'), (youtube, 'youtube')]
            entries = [(sources[recording][kind]['id'], recording, None, kind,
                        sources[recording][kind]['id']) for recording, kind in selected]
            pid = store.playlists.create_device_playlist('Private Delete/Undo check', entries,
                account_id=account if mirrored else None, now=1)
            fields = ('recording_id', 'playback_source_policy', 'source_pin_id')

            def choices(playlist):
                return [tuple(row[field] for field in fields)
                        for row in store.playlists.device_playlist(playlist)['entries']]

            expected = choices(pid)
            provider = MirrorClient()
            clients = {account: provider} if mirrored else {}
            if mirrored:
                assert store.playlists.reconcile_mirror(pid, clients) == 'confirmed'
            before = {item.id for item in store.actions.get_actions()}
            with _http(store, clients) as http:
                assert http.post('/playlists/delete', data={'ids': str(pid)}).status_code == 200
                [action] = [item for item in store.actions.get_actions() if item.id not in before]
                if mirrored:
                    assert action.id in queued_playlist_deletions(store)
                    run_playlist_delete(store, action.id, clients, 4)
                assert store.playlists.get_playlist(pid) is None
                assert http.post(f'/undo/{action.id}').status_code == 303
                assert store.actions.get_action(action.id).status == 'undone'
            step, = json.loads(store.actions.get_action(action.id).undo_json)['recovery']['steps']
            restored = step['local_created_id' if mirrored else 'created_id']
            assert choices(restored) == expected
            restored_ids.append((restored, expected))
            evidence.append({'mirrored': mirrored, 'playlist': restored, 'choices': expected,
                             'controlled_local_audio': controlled_audio,
                             'controlled_remote_creates': provider.creations})
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()

    reopened = Store(path)
    with closing(reopened.conn):
        reopened.init_schema()
        for playlist, expected in restored_ids:
            actual = [tuple(entry[field] for field in ('recording_id', 'playback_source_policy', 'source_pin_id'))
                      for entry in reopened.playlists.device_playlist(playlist)['entries']]
            assert actual == expected
        assert not reopened.conn.execute('PRAGMA foreign_key_check').fetchall()
    report_file('playlist-delete-undo-actual.json').write_text(json.dumps(evidence, indent=2))
