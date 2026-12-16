"""A failed merge Undo must retain the keeper's usable copy until sources are restored."""
from tests.file_content_support import read_bytes as original_bytes
from tests.file_content_support import patch_byte_reads
import json

import pytest

from tests.conftest import _track
from tests.test_undo_recovery import RecoveryClient, _journal
from yt_playlist.core import fao
from yt_playlist.core.migrations import playback_action_formats
from yt_playlist.library import executor, playlist_undo, playlist_backups
from yt_playlist.library.undo_conflicts import playlist_state
from yt_playlist.repos import collection_documents
from yt_playlist.util.action_kinds import APPLY_MERGE


@pytest.fixture
def merged(store, tmp_path, monkeypatch):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    client = RecoveryClient({"SOURCE": ["b"], "KEEP": ["a", "b"]})
    iid = store.accounts.upsert_account("Main", None, True)
    source = store.playlists.upsert_playlist(iid, "SOURCE", "Source", 1, "", 1)
    a = store.tracks.upsert_track("a", "a", "Artist", None, 200)
    # This saved keeper was imported before the forward merge appended b.
    store.playlists.publish_playlist_snapshot(
        iid, "KEEP", "KEEP", [a], 1, expected_revision=0,
        remote_items=[{'video_id': 'a', 'handle': 'KEEP-0'}])
    backup = playlist_backups.backup_playlist(store, source, 2, client)
    client.delete_playlist("SOURCE")
    store.playlists.remove_playlist(source)
    undo = {"backups": [backup], "restored": [
        {"ytm": "KEEP", "identity": iid, "prev": ["a"], "post": ["a", "b"]},
    ]}
    aid = store.actions.record_action(APPLY_MERGE, "{}", "{}", "executed", json.dumps(undo), 2)
    return client, iid, aid, undo


def migrate_partial_journal(store, aid):
    # The old writer saved keeper-first journals, with SQL positions already
    # in execution order. Reproduce the installed document directly.
    facts = store.actions.repository.get_action(aid)
    value = store.actions.documents.read(facts['row'], 'action', aid)
    undo = json.loads(value['undo'])
    journal = undo['recovery']
    journal['version'] = 1
    journal['steps'].sort(key=lambda step: step['kind'] != 'keeper')
    value['undo'] = json.dumps(undo)
    with store.conn.atomic():
        reference = collection_documents.publish(store.conn, 'action', aid, value)
        store.conn.execute('UPDATE actions SET recovery_filename=?,recovery_digest=?,recovery_bytes=? WHERE id=?',
                           (*reference, aid))
        playback_action_formats.install(store.conn, None)
    assert _journal(store, aid)['version'] == 2


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("failure", ["backup_read", "account", "create", "restore"])
def test_merge_source_failures_preserve_keeper_and_resume_safely(store, merged, monkeypatch,
                                                               legacy, failure):
    client, iid, aid, undo = merged
    if legacy:
        undo["recovery"] = {"version": 2, "steps": playlist_undo._steps(undo, aid)}
        action = store.actions.claim_undo(aid, 2)
        store.actions.save_undo_progress(aid, undo, 2, failed=True,
                                         claim_token=action.execution_token)
        migrate_partial_journal(store, aid)
    clients = {iid: client}
    backup = json.loads(store.actions.get_action(aid).undo_json)["backups"][0]
    with monkeypatch.context() as patch:
        if failure == "backup_read":
            read = original_bytes

            def unreadable(path, *args, **kwargs):
                if str(path) == backup:
                    raise OSError("Backup unavailable")
                return read(path, *args, **kwargs)

            patch_byte_reads(patch, unreadable)
        elif failure == "account":
            clients = {}
        elif failure == "create":
            patch.setattr(client, "reject_create_after", 0)
        else:
            patch.setattr(client, "reject_add", True)
        with pytest.raises(ValueError, match="Undo incomplete"):
            playlist_undo.undo_action(store, aid, clients, 3)
    assert [t["videoId"] for t in client._tracks["KEEP"]] == ["a", "b"]
    assert not client.removed
    journal = _journal(store, aid)
    assert journal["version"] == 2 and journal["steps"][0]["kind"] == "backup"
    if failure == "backup_read":
        assert journal["error"] == "Backup unavailable"
    source = journal["steps"][0]
    marker, created_id = source["marker"], source.get("created_id")
    playlist_undo.undo_action(store, aid, {iid: client}, 4)
    assert [t["videoId"] for t in client._tracks["KEEP"]] == ["a"]
    assert [t["videoId"] for t in client._tracks["PL_NEW_0"]] == ["b"]
    assert len(client.created) == 1
    source = _journal(store, aid)["steps"][0]
    assert source["marker"] == marker
    assert not created_id or source["created_id"] == created_id
    assert store.actions.get_action(aid).status == "undone"


def test_completed_source_is_rechecked_before_retrying_keeper_and_later_edits_survive(
    store, merged, monkeypatch,
):
    client, iid, aid, _ = merged
    remove = client.remove_playlist_items
    monkeypatch.setattr(client, "remove_playlist_items", lambda *args: "STATUS_FAILED")
    with pytest.raises(ValueError, match="Undo incomplete"):
        playlist_undo.undo_action(store, aid, {iid: client}, 3)
    assert _journal(store, aid)["steps"][0]["phase"] == "complete"
    client._tracks["PL_NEW_0"] = []
    monkeypatch.setattr(client, "remove_playlist_items", remove)
    with pytest.raises(ValueError, match="restored source is missing or has changed"):
        playlist_undo.undo_action(store, aid, {iid: client}, 4)
    assert [t["videoId"] for t in client._tracks["KEEP"]] == ["a", "b"]
    client._tracks["PL_NEW_0"] = [_track("b", "b", "Artist"), _track("later", "Later", "Artist")]
    playlist_undo.undo_action(store, aid, {iid: client}, 5)
    assert len(client.created) == 1
    assert [t["videoId"] for t in client._tracks["PL_NEW_0"]] == ["b", "later"]
    assert [t["videoId"] for t in client._tracks["KEEP"]] == ["a"]


def test_retry_reconciles_changed_sources_without_recreating_the_restored_source(store, merged, monkeypatch):
    client, iid, aid, undo = merged
    undo['restored'][0]['post_state'] = playlist_state(client.get_playlist('KEEP'))
    store.actions.update_action(aid, 'executed', 2, json.dumps(undo))
    client._tracks['KEEP'][1]['videoId'] = 'saved-b'
    with monkeypatch.context() as failure:
        failure.setattr(client, 'remove_playlist_items', lambda *args: 'STATUS_FAILED')
        with pytest.raises(ValueError, match='Undo incomplete'):
            playlist_undo.undo_action(store, aid, {iid: client}, 3)
    steps = _journal(store, aid)['steps']
    assert steps[0]['phase'] == 'complete'
    assert steps[1]['target'] == ['a']
    assert [track['videoId'] for track in client._tracks['KEEP']] == ['a', 'saved-b']
    client._tracks['KEEP'][0]['videoId'] = 'saved-a'
    client._tracks['KEEP'][1]['videoId'] = 'new-saved-b'
    client._tracks['KEEP'].append(_track('later', 'Later', 'Artist', set_video_id='later'))

    playlist_undo.undo_action(store, aid, {iid: client}, 4)
    assert [track['videoId'] for track in client._tracks['KEEP']] == ['saved-a', 'later']
    assert len(client.created) == 1
    assert [track['videoId'] for track in client._tracks['PL_NEW_0']] == ['b']
    assert store.actions.get_action(aid).status == 'undone'


def test_legacy_partial_journal_retains_created_id_and_conflict_baselines(store, merged):
    client, iid, aid, _ = merged
    client.reject_add = True
    with pytest.raises(ValueError, match="Undo incomplete"):
        playlist_undo.undo_action(store, aid, {iid: client}, 3)
    source = _journal(store, aid)["steps"][0]
    assert source["created_id"] == "PL_NEW_0" and source["phase"] == "restoring"
    migrate_partial_journal(store, aid)
    # Failure before another restore write lets us inspect the migrated state exactly.
    with pytest.raises(ValueError, match="Account .* unavailable"):
        playlist_undo.undo_action(store, aid, {}, 4)
    migrated = _journal(store, aid)
    assert migrated["version"] == 2 and migrated["steps"][0] == source
    client.reject_add = False
    playlist_undo.undo_action(store, aid, {iid: client}, 5)
    assert len(client.created) == 1
    assert [t["videoId"] for t in client._tracks["PL_NEW_0"]] == ["b"]
    assert [t["videoId"] for t in client._tracks["KEEP"]] == ["a"]
