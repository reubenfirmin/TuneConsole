import json

import pytest

from tests.conftest import FakeClient, _track
from tests.test_undo_order import OccurrenceClient, isolated_data_dir
from tests.test_playlist_mirroring import MirrorClient
from yt_playlist.library import executor, playlist_commands, playlist_creation, playlist_undo
from yt_playlist.library.undo_conflicts import playlist_state
from tests.sync_support import refresh_playlist
from yt_playlist.util.action_kinds import APPLY_MERGE, COPY_PLAYLIST


def _merge_action(store, before, after, client, *, evidence=True):
    iid = store.accounts.upsert_account("Main", None, True)
    original = OccurrenceClient(after)
    refresh_playlist(store, iid, original, 'KEEP', 'Kept', 1)
    client.serial = max(client.serial, len(after))
    # Later edits retain the occurrence handles of surviving songs. A fixture
    # that renumbers them on removal describes replacements, not removals.
    for index, track in enumerate(client._tracks['KEEP']):
        if track['videoId'] in after:
            track['setVideoId'] = f"item-{after.index(track['videoId'])}"
        else:
            track['setVideoId'] = f'later-{index}'
    entry = {"ytm": "KEEP", "identity": iid, "prev": before}
    if evidence:
        entry.update(post=after, post_state=playlist_state(original.get_playlist("KEEP", limit=None)))
    aid = store.actions.record_action(APPLY_MERGE, "{}", "{}", "executed",
                               json.dumps({"restored": [entry]}), 1)
    return iid, aid


@pytest.mark.parametrize("before,after,current,expected", [
    (["a", "b", "c"], ["a", "c"], ["a", "x", "c"], ["a", "x", "b", "c"]),
    (["a", "b", "c"], ["a", "c"], ["a"], ["a", "b"]),
    (["a", "b"], ["a", "b", "d"], ["a", "b", "d", "x"], ["a", "b", "x"]),
    (["a", "b"], ["a", "b", "d"], ["a", "d"], ["a"]),
    (["a", "b", "c"], ["a", "c"], ["x", "a", "c", "y"], ["x", "a", "b", "c", "y"]),
])
def test_inverse_preserves_independent_later_additions_and_removals(
        store, before, after, current, expected):
    client = OccurrenceClient(current)
    iid, aid = _merge_action(store, before, after, client)
    undo_action = playlist_undo.undo_action
    undo_action(store, aid, {iid: client}, 2)
    assert [t["videoId"] for t in client._tracks["KEEP"]] == expected
    assert store.actions.get_action(aid).status == "undone"


@pytest.mark.parametrize("before,after,current", [
    (["a", "b", "c"], ["a", "c"], ["c", "a"]),
    (["a", "b", "c"], ["a", "c"], ["a", "b", "c"]),
    (["a", "b", "a"], ["a", "a"], ["a", "x", "a"]),
])
def test_conflicting_edits_are_preserved_and_reported(store, before, after, current):
    client = OccurrenceClient(current)
    iid, aid = _merge_action(store, before, after, client)
    with pytest.raises(ValueError, match="Undo conflict"):
        playlist_undo.undo_action(store, aid, {iid: client}, 2)
    assert not client.added and not client.removed and not client.edited
    assert [t["videoId"] for t in client._tracks["KEEP"]] == current
    assert store.actions.get_action(aid).status != "undone"


def test_later_replacement_of_action_added_occurrence_is_not_removed(store):
    client = OccurrenceClient(["a", "d"])
    iid, aid = _merge_action(store, ["a"], ["a", "d"], client)
    client._tracks["KEEP"][1]["setVideoId"] = "replacement"
    with pytest.raises(ValueError, match="replaced"):
        playlist_undo.undo_action(store, aid, {iid: client}, 2)
    assert not client.removed


@pytest.mark.parametrize('edit,expected', [
    ('none', ['saved-a', 'b', 'saved-c']),
    ('add', ['saved-a', 'b', 'saved-c', 'later']),
    ('remove', ['saved-a', 'b']),
    ('replace', ['saved-a', 'b', 'saved-c', 'replacement']),
])
def test_source_changes_on_the_same_occurrences_do_not_become_later_edits(store, edit, expected):
    client = OccurrenceClient(['a', 'c', 'd'])
    iid, aid = _merge_action(store, ['a', 'b', 'c'], ['a', 'c', 'd'], client)
    for track in client._tracks['KEEP']:
        track['videoId'] = 'saved-' + track['videoId']
    if edit == 'add':
        client._tracks['KEEP'].append(_track('later', 'Later', 'Artist', set_video_id='later'))
    elif edit == 'remove':
        client._tracks['KEEP'].pop(1)
    elif edit == 'replace':
        client._tracks['KEEP'][-1] = _track('replacement', 'Replacement', 'Artist', set_video_id='replacement')

    playlist_undo.undo_action(store, aid, {iid: client}, 2)
    assert [track['videoId'] for track in client._tracks['KEEP']] == expected
    assert store.actions.get_action(aid).status == 'undone'


def test_source_change_without_the_original_item_id_is_preserved(store):
    client = OccurrenceClient(['a', 'd'])
    iid, aid = _merge_action(store, ['a'], ['a', 'd'], client)
    client._tracks['KEEP'][1] = _track('different-d', 'D', 'Artist', set_video_id='new-item')
    playlist_undo.undo_action(store, aid, {iid: client}, 2)
    assert [track['videoId'] for track in client._tracks['KEEP']] == ['a', 'different-d']
    assert client._tracks['KEEP'][1]['setVideoId'] == 'new-item'
    assert not client.removed


@pytest.mark.parametrize("change", ["add", "remove", "reorder", "rename", "description", "replace"])
@pytest.mark.parametrize("move", [False, True])
def test_edited_copy_destination_is_never_deleted(store, monkeypatch, tmp_path, change, move):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("Main", None, True)
    pid = store.playlists.upsert_playlist(iid, "SOURCE", "Source", 2, "", 1)
    tids = [store.tracks.upsert_track(v, v, "Artist", None, 200) for v in ("a", "b")]
    store.playlists.set_playlist_tracks(pid, tids)
    source_client = FakeClient(tracks={"SOURCE": [_track(v, v, "Artist", set_video_id=v) for v in ("a", "b")]})
    if move:
        iid = store.accounts.upsert_account("Target", None, False)
        client = FakeClient(catalog=source_client._catalog)
        get = client.get_playlist
        metadata = {}

        def detail(remote, **kwargs):
            result = get(remote, **kwargs)
            # The capture must see the actual description, including the
            # transfer marker committed before YouTube creation.
            _, title, description = next(row for row in client.created if row[0] == remote)
            return {**result, 'title': title, 'description': description, **metadata}

        monkeypatch.setattr(client, 'get_playlist', detail)
        playlist_commands.copy_or_move_playlist(store, pid, iid, source_client, client, 1, delete_source=True)
        aid = store.actions.get_actions()[0].id
        created = json.loads(store.actions.get_action(aid).undo_json)['new_ytm']
        tracks = client._tracks[created]
    else:
        client = MirrorClient()
        copied = playlist_creation.copy_playlist(store, [pid], 'Copy', client, 1)['db_pid']
        aid = store.actions.get_actions()[0].id
        assert client.creations == 0
        assert store.youtube.reconcile_mirror(copied, {iid: client}) == 'pending_update'
        assert store.youtube.reconcile_mirror(copied, {iid: client}) == 'confirmed'
        created = store.playlists.get_playlist(copied).provider_playlist_id
        metadata = client.playlists[created]
        tracks = metadata['tracks']
    if change == "add":
        tracks.append(_track("later", "Later", "Artist"))
    elif change == "remove":
        tracks.pop()
    elif change == "reorder":
        tracks.reverse()
    elif change == "replace":
        tracks[0] = {**tracks[0], "setVideoId": "replaced"}
    else:
        metadata["title" if change == "rename" else "description"] = "Edited later"
    if not move and change in ('description', 'replace'):
        # A later worker observation must not redefine the copy's original
        # post-action snapshot and make independent edits safe to delete.
        assert store.youtube.reconcile_mirror(copied, {iid: client}) == 'confirmed'
    writes = None if move else client.writes
    with pytest.raises(ValueError, match="created playlist has changed"):
        playlist_undo.undo_action(store, aid, {1: source_client, iid: client}, 2)
    if move:
        assert not client.deleted
    else:
        assert created in client.playlists and client.writes == writes
        assert store.playlists.get_playlist(copied) is not None
    assert store.actions.get_action(aid).status != "undone"


@pytest.mark.parametrize('mirrored', [False, True])
def test_local_copy_undo_removes_only_the_unchanged_copy(store, monkeypatch, tmp_path, mirrored):
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    iid = store.accounts.upsert_account('Main', None, True)
    source = store.playlists.create_device_playlist('Source', [
        (tid := store.tracks.upsert_track(v, v, 'Artist', available=True),
         store.tracks.catalog_subject(tid)['recording_id'], None) for v in ('a', 'b', 'a')], account_id=iid)
    client = MirrorClient()
    copied = playlist_creation.copy_playlist(store, [source], 'Copy', client, 1)['db_pid']
    action = store.actions.get_actions()[0]
    assert len(store.playlists.device_playlist(copied)['entries']) == 3
    if mirrored:
        assert store.youtube.reconcile_mirror(copied, {iid: client}) == 'pending_update'
        assert store.youtube.reconcile_mirror(copied, {iid: client}) == 'confirmed'
    playlist_undo.undo_action(store, action.id, {iid: client}, 2)
    assert store.actions.get_action(action.id).status == 'undone'
    assert store.playlists.get_playlist(copied) is None
    assert len(store.playlists.device_playlist(source)['entries']) == 3
    assert not client.playlists
    assert client.creations == int(mirrored)


@pytest.mark.parametrize('mirrored', [False, True])
def test_local_copy_undo_preserves_later_local_edits(store, monkeypatch, tmp_path, mirrored):
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    iid = store.accounts.upsert_account('Main', None, True)
    tid = store.tracks.upsert_track('a', 'Song', 'Artist', available=True)
    source = store.playlists.create_device_playlist('Source', [
        (tid, store.tracks.catalog_subject(tid)['recording_id'], None)], account_id=iid)
    client = MirrorClient()
    copied = playlist_creation.copy_playlist(store, [source], 'Copy', client, 1)['db_pid']
    action = store.actions.get_actions()[0]
    if mirrored:
        assert store.youtube.reconcile_mirror(copied, {iid: client}) == 'pending_update'
        assert store.youtube.reconcile_mirror(copied, {iid: client}) == 'confirmed'
    current = store.playlists.device_playlist(copied)
    store.playlists.edit_device_playlist(copied, current['content_hash'], 'settings', title='Edited later')
    writes = client.writes
    with pytest.raises(ValueError, match='created playlist has changed'):
        playlist_undo.undo_action(store, action.id, {iid: client}, 2)
    assert store.playlists.get_playlist(copied).title == 'Edited later'
    assert client.creations == int(mirrored) and client.writes == writes


def test_unknown_copy_delete_is_not_replayed_or_recreated_by_mirroring(store, monkeypatch, tmp_path):
    monkeypatch.setenv('YT_PLAYLIST_HOME', str(tmp_path))
    iid = store.accounts.upsert_account('Main', None, True)
    tid = store.tracks.upsert_track('a', 'Song', 'Artist', available=True)
    source = store.playlists.create_device_playlist('Source', [
        (tid, store.tracks.catalog_subject(tid)['recording_id'], None)], account_id=iid)
    client = MirrorClient()
    copied = playlist_creation.copy_playlist(store, [source], 'Copy', client, 1)['db_pid']
    action = store.actions.get_actions()[0]
    assert store.youtube.reconcile_mirror(copied, {iid: client}) == 'pending_update'
    assert store.youtube.reconcile_mirror(copied, {iid: client}) == 'confirmed'
    remote = store.playlists.get_playlist(copied).provider_playlist_id
    deletes = []

    def lost_delete(identity):
        deletes.append(identity)
        raise TimeoutError('Deletion acknowledgement lost')

    monkeypatch.setattr(client, 'delete_playlist', lost_delete)
    with pytest.raises(ValueError, match='not confirmed deletion'):
        playlist_undo.undo_action(store, action.id, {iid: client}, 2)
    with pytest.raises(ValueError, match='no deletion was replayed'):
        playlist_undo.undo_action(store, action.id, {iid: client}, 3)
    assert deletes == [remote] and remote in client.playlists
    # A later 404 belongs to the saved Undo; background mirroring must not
    # unlink the old mirror and create a replacement before Undo reconciles it.
    del client.playlists[remote]
    with pytest.raises(ValueError, match='prior remote outcome is unknown'):
        store.youtube.reconcile_mirror(copied, {iid: client})
    assert client.creations == 1 and store.playlists.get_playlist(copied) is not None
    playlist_undo.undo_action(store, action.id, {iid: client}, 4)
    assert store.actions.get_action(action.id).status == 'undone'
    assert store.playlists.get_playlist(copied) is None and deletes == [remote]
    assert store.playlists.get_playlist(source) is not None


@pytest.mark.parametrize("kind", [APPLY_MERGE, COPY_PLAYLIST])
def test_legacy_actions_without_post_action_evidence_require_manual_review(store, kind):
    client = OccurrenceClient(["a", "later"])
    iid, aid = _merge_action(store, ["a", "b"], ["a"], client, evidence=False)
    if kind == COPY_PLAYLIST:
        aid = store.actions.record_action(kind, "{}", "{}", "executed", json.dumps({
            "new_ytm": "KEEP", "target_identity": iid}), 1)
    with pytest.raises(ValueError, match="snapshot could not be verified or was not saved"):
        playlist_undo.undo_action(store, aid, {iid: client}, 2)
    assert not client.deleted and not client.removed and not client.added
    assert store.actions.get_action(aid).status != "undone"


def test_forward_merge_records_actual_post_action_sequence(store):
    iid = store.accounts.upsert_account("Main", None, True)
    ta = store.tracks.upsert_track("a", "A", "Artist", None, 200)
    tb = store.tracks.upsert_track("b", "B", "Artist", None, 200)
    tc = store.tracks.upsert_track("c", "C", "Artist", None, 200)
    a = store.playlists.upsert_playlist(iid, "KEEP", "A", 2, "", 1)
    b = store.playlists.upsert_playlist(iid, "OTHER", "B", 1, "", 1)
    store.playlists.set_playlist_tracks(a, [ta, tb])
    store.playlists.set_playlist_tracks(b, [tc])
    client = OccurrenceClient(["a", "b"])
    client._tracks["OTHER"] = []
    executor.apply_result(store, {iid: client}, [a, b], ["a", "c"], "all", 2)
    entries = json.loads(store.actions.get_actions()[0].undo_json)["restored"]
    for entry in entries:
        assert entry["post"] == ["a", "c"]
        assert entry["local"] is True
        assert entry["post_local_revision"] == store.youtube.mirror_state(entry["playlist_id"])["local_revision"]
