import json

import pytest

from tests.test_undo_recovery import RecoveryClient
from yt_playlist.core import fao
from yt_playlist.library import playlist_commands, playlist_undo
from tests import sync_support as sync
from yt_playlist.library import generated_acquisition as playlist_generated
from yt_playlist.library.playlist_metadata import GENERATED_DESCRIPTION, PROMOTED_DESCRIPTION


def test_group_names_cannot_adopt_or_quarantine_and_stale_sync_cannot_revoke_adoption(store):
    iid = store.accounts.upsert_account('main', None, True)
    pid = store.playlists.upsert_playlist(iid, 'PL', 'Mix', 0, '', 1)
    store.playlists.set_playlist_group('PL', 'Generated')
    assert store.rec_eligibility.excluded_playlist_ids() == set()
    store.playlists.mark_generated_playlist('PL')
    store.playlists.set_playlist_group('PL', 'Road trips')
    assert store.rec_eligibility.excluded_playlist_ids() == {pid}
    store.playlists.reconcile_playlist_provenance('PL', None)
    assert store.rec_eligibility.excluded_playlist_ids() == {pid}
    store.history.record_play_event(iid, 'song', 'video', 10, playlist_ytm_id='PL', source_timezone='UTC')
    store.playlists.adopt_generated_playlist('PL')
    store.playlists.reconcile_playlist_provenance('PL', GENERATED_DESCRIPTION)
    assert store.rec_eligibility.excluded_playlist_ids() == set()
    assert store.playlists.get_playlist_groups()['PL'] == 'Road trips'
    assert store.rec_evidence.generated_only_keys_between(0, 86400) == {'song'}
    assert store.trends.ledger_day_counts() == []


@pytest.mark.parametrize('generated,adopted,operation', [
    (True, False, 'manual'), (True, False, 'gc'),
    (True, True, 'manual'), (False, True, 'manual')])
def test_recovery_preserves_policy_groups_and_remote_markers(store, tmp_path, monkeypatch,
                                                           generated, adopted, operation, consumer_store):
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    iid = store.accounts.upsert_account('main', None, True)
    pid = store.playlists.upsert_playlist(iid, 'SOURCE', 'Mix', 1, '', 1)
    tid = store.tracks.upsert_track('a', 'A', 'Artist', None, 200)
    store.playlists.set_playlist_tracks(pid, [tid])
    store.playlists.set_playlist_group('SOURCE', 'Road trips')
    client = RecoveryClient({'SOURCE': ['a']})
    if generated:
        store.playlists.mark_generated_playlist('SOURCE')
        client.metadata['SOURCE']['description'] = GENERATED_DESCRIPTION
        if adopted:
            store.playlists.adopt_generated_playlist('SOURCE')
            client.metadata['SOURCE']['description'] = PROMOTED_DESCRIPTION
    saved = store.playlists.device_playlist(pid)
    if operation == 'gc':
        assert playlist_generated.gc_generated_playlists(store, {iid: client}, 40 * 86400, grace_days=1)
    else:
        playlist_commands.delete_playlist(store, pid, client, 40 * 86400)
    action = store.actions.get_actions()[0]
    snapshot = json.loads(fao.read(json.loads(action.undo_json)['backup']).bytes)
    assert snapshot['snapshot_version'] == 3
    assert snapshot['local_playlist'] == saved
    assert snapshot['group'] == 'Road trips'
    playlist_undo.undo_action(store, action.id, {iid: client}, 40 * 86400 + 1)
    new_id = client.created[0][0]
    assert store.playlists.get_playlist_groups()[new_id] == 'Road trips'
    assert store.playlists.is_quarantined_playlist(new_id) == (generated and not adopted)
    # Another install sees only remote metadata, so it must reach the same policy decision.
    other = consumer_store()
    other_id = other.accounts.upsert_account('other', None, True)
    sync.refresh_playlist(other, other_id, client, new_id, 'Mix', 40 * 86400 + 2)
    assert other.playlists.is_quarantined_playlist(new_id) == (generated and not adopted)
    other.conn.close()
