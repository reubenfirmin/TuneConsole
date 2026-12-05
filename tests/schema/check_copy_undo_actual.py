"""Copy and undo real ordered playlists only inside a managed library snapshot."""
import json
from contextlib import closing

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.test_playlist_mirroring import MirrorClient
from yt_playlist.core.store import Store
from yt_playlist.library.playlist_creation import copy_playlist
from yt_playlist.library.playlist_undo import undo_action


def test_real_playlist_copy_undo_preserves_source_and_later_edits():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    fields = ('track_source_id', 'recording_id', 'recording_reference',
              'playback_source_policy', 'source_pin_id')
    with closing(store.conn):
        store.init_schema()
        source = next(p for p in store.playlists.get_playlists()
                      if p.account_id is not None and p.provider_playlist_id not in ('LM', 'SE')
                      and 2 <= p.track_count <= 100)
        before = store.playlists.device_playlist(source.id)
        expected = [tuple(entry[field] for field in fields) for entry in before['entries']]
        assert len(expected) >= 2
        client = MirrorClient()
        copies = []
        for mirrored in (False, True):
            copied = copy_playlist(store, [source.id], 'Private copy undo check', None, 1)['db_pid']
            action = next(action for action in store.actions.get_actions()
                          if json.loads(action.undo_json or '{}').get('local_copy', {}).get('playlist_id') == copied)
            saved = store.playlists.device_playlist(copied)
            assert [tuple(entry[field] for field in fields) for entry in saved['entries']] == expected
            if mirrored:
                assert store.playlists.reconcile_mirror(copied, {source.account_id: client}) == 'confirmed'
                remote = store.playlists.get_playlist(copied).provider_playlist_id
                title = client.playlists[remote]['title']
                client.playlists[remote]['title'] = 'Independent edit'
                writes = client.writes
                with pytest.raises(ValueError, match='created playlist has changed'):
                    undo_action(store, action.id, {source.account_id: client}, 2)
                assert client.playlists[remote]['title'] == 'Independent edit'
                assert client.writes == writes
                client.playlists[remote]['title'] = title
            copies.append((copied, action.id))
    # Persisted actions must recover after restart, including a rejected Undo.
    reopened = Store(path)
    with closing(reopened.conn):
        reopened.init_schema()
        for copied, action in copies:
            undo_action(reopened, action, {source.account_id: client}, 3)
            assert reopened.playlists.get_playlist(copied) is None
            assert reopened.actions.get_action(action).status == 'undone'
        assert reopened.playlists.device_playlist(source.id) == before
        assert not client.playlists and client.creations == 1
        report.update(source_entries=len(expected), recovered_copies=len(copies),
                      schema=reopened.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0])
    report_file('copy-undo.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
