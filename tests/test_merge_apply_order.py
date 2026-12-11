"""Local-first merge applies exact editor order instantly and reconciles remotely in background."""
import json
import re

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient, _track
from tests.web_support import complete_merge_update
from yt_playlist.library import executor
from yt_playlist.library.playlist_deletion import (
    queued_playlist_deletions, reconcile_deletion, run_playlist_delete,
)
from yt_playlist.library.playlist_undo import undo_action
from yt_playlist.web.app import create_app


class MergeClient(FakeClient):
    def add_playlist_items(self, playlistId, videoIds, *, duplicates=False):
        start = len(self._tracks.get(playlistId, []))
        result = super().add_playlist_items(playlistId, videoIds, duplicates=duplicates)
        tracks = self._tracks[playlistId]
        for index in range(start, len(tracks)):
            tracks[index] = {**tracks[index], "setVideoId": f"{playlistId}-added-{len(self.added)}-{index}"}
        result["playlistEditResults"] = [
            {"videoId": track["videoId"], "setVideoId": track["setVideoId"]}
            for track in tracks[start:]]
        return result


@pytest.fixture
def merge(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("Main", None, True)

    def setup(before, source):
        client = MergeClient(tracks={name: [_track(v, v.upper(), "Artist", set_video_id=f"{name}-{i}")
                                            for i, v in enumerate(videos)]
                                     for name, videos in (("KEEP", before), ("SOURCE", source))},
                             catalog={v: _track(v, v.upper(), "Artist") for v in (*before, *source)})
        playlists = []
        for name, title, videos in (("KEEP", "Keeper", before), ("SOURCE", "Source", source)):
            tids = [store.tracks.upsert_track(v, v.upper(), "Artist", None, 200) for v in videos]
            playlist = store.playlists.publish_playlist_snapshot(
                iid, name, title, tids, 1, expected_revision=0,
                remote_items=[{'video_id': track['videoId'], 'handle': track['setVideoId']}
                              for track in client._tracks[name]])
            playlists.append(playlist)
        return iid, *playlists, client

    return setup


@pytest.mark.parametrize("before,desired", [
    (["b", "a"], ["a", "b"]),
    (["a", "c"], ["a", "b", "c"]),
    (["d", "b", "a"], ["a", "b", "c", "d"]),
    (["b", "a", "b"], ["a", "b"]),
])
def test_merge_applies_exact_order_and_saves_verified_undo(merge, store, before, desired):
    iid, keep, other, client = merge(before, desired)
    result = executor.apply_result(store, {iid: client}, [keep, other], desired, keep, 2)
    # Local keeper matches desired order immediately with zero synchronous YouTube calls.
    assert [e["primary_video_id"] for e in store.playlists.device_playlist(keep)["entries"]] == desired
    assert result["deleted"] == ["Source"]
    assert store.playlists.get_playlist(other) is None
    assert client.deleted == [] and client.added == []
    action = store.actions.get_actions()[0]
    assert action.status == "delete_pending"
    entry = json.loads(action.undo_json)["restored"][0]
    assert entry["prev"] == before and entry["post"] == desired
    assert entry["local"] is True
    # Background deletion deletes SOURCE on YouTube and marks action executed.
    assert queued_playlist_deletions(store) == [action.id]
    run_playlist_delete(store, action.id, {iid: client}, 2.5)
    assert client.deleted == ["SOURCE"]
    assert store.actions.get_action(action.id).status == "executed"
    # Undo restores keeper locally and recreates SOURCE remotely.
    undo_action(store, action.id, {iid: client}, 3)
    assert [e["primary_video_id"] for e in store.playlists.device_playlist(keep)["entries"]] == before
    assert len(client.created) == 1
    assert store.actions.get_action(action.id).status == "undone"


def test_merge_undo_before_background_delete_cancels_remote_deletion(merge, store):
    iid, keep, source, client = merge(["a"], ["b"])
    executor.apply_result(store, {iid: client}, [keep, source], ["a", "b"], keep, 2)
    action = store.actions.get_actions()[0]
    assert action.status == "delete_pending"
    assert client.deleted == []
    # Undo before background deletion runs cancels the queued deletion with zero remote deletes/creates.
    undo_action(store, action.id, {iid: client}, 3)
    assert client.deleted == [] and client.created == []
    assert queued_playlist_deletions(store) == []
    assert [e["primary_video_id"] for e in store.playlists.device_playlist(keep)["entries"]] == ["a"]
    assert store.playlists.get_playlist_for_account(iid, "SOURCE") is not None
    assert store.actions.get_action(action.id).status == "undone"


def test_merge_undo_preserves_a_later_local_keeper_edit(merge, store):
    iid, keep, source, client = merge(["a"], ["b"])
    executor.apply_result(store, {iid: client}, [keep, source], ["a", "b"], keep, 2)
    action = store.actions.get_actions()[0]
    run_playlist_delete(store, action.id, {iid: client}, 2.5)
    assert client.deleted == ["SOURCE"]
    store.playlists.append_video_tracks(keep, [_track("c", "C", "Artist")])

    with pytest.raises(ValueError, match="local edits were preserved"):
        undo_action(store, action.id, {iid: client}, 3)
    assert [item['video_id'] for item in
            store.playlists.repository.mirror_state(keep)['entries']] == ["a", "b", "c"]
    assert len(client.created) == 1
    # Retrying Undo does not create a second duplicate of SOURCE.
    with pytest.raises(ValueError, match="local edits were preserved"):
        undo_action(store, action.id, {iid: client}, 4)
    assert len(client.created) == 1


@pytest.mark.parametrize("sort,mode,expected", [
    ("alpha", "interleaved", ["a", "b", "c"]),
    ("alpha", "ducks", ["b", "a", "c"]),
    ("playlist", "interleaved", ["c", "b", "a"]),
    ("playlist", "ducks", ["b", "c", "a"]),
])
def test_apply_matches_the_rendered_editor_for_every_ordering_mode(merge, store, sort, mode, expected):
    iid, keep, other, client = merge(["b", "a"], ["c", "b"])
    app = create_app(store, lambda: {iid: client}, now_fn=lambda: 2, background_work=False)
    with TestClient(app, base_url="http://127.0.0.1") as web:
        ids = f"{keep},{other}"
        assert web.get(f"/merge?ids={ids}").status_code == 200
        for field, value in (("sort", sort), ("mode", mode)):
            preview = complete_merge_update(web, f"/merge/update?ids={ids}", data={"field": field, "value": value})
        shown = re.findall(r'class="tk-t" href="/track/([^?"/]+)', preview.text)
        assert shown == expected
        response = web.post(f"/merge/apply?ids={ids}")
        assert response.status_code == 200 and response.headers.get("HX-Redirect")
        assert [e["primary_video_id"] for e in store.playlists.device_playlist(keep)["entries"]] == shown
        assert store.playlists.get_playlist(other) is None
        assert store.actions.get_draft(ids) is None


@pytest.mark.parametrize("committed", [False, True])
def test_background_merge_deletion_reconciles_lost_receipt(merge, store, monkeypatch, committed):
    iid, keep, other, client = merge(['a'], ['a', 'b'])
    delete = client.delete_playlist
    attempts = []

    def lost_receipt(playlist):
        attempts.append(playlist)
        if committed:
            delete(playlist)
        raise TimeoutError('deleted but response lost')

    monkeypatch.setattr(client, 'delete_playlist', lost_receipt)
    app = create_app(store, lambda: {iid: client}, now_fn=lambda: 2, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as web:
        ids = f'{keep},{other}'
        web.get(f'/merge?ids={ids}')
        response = web.post(f'/merge/apply?ids={ids}')
    assert response.status_code == 200 and response.headers.get('HX-Redirect')
    assert store.playlists.get_playlist(other) is None and store.actions.get_draft(ids) is None
    action, = [a for a in store.actions.get_actions() if a.kind == 'apply_merge']
    if action.status == 'delete_pending':
        with pytest.raises(TimeoutError):
            run_playlist_delete(store, action.id, {iid: client}, 2.5)
    assert attempts == ['SOURCE']
    reconciled = store.actions.get_action(action.id)
    undo = json.loads(reconciled.undo_json)
    assert undo['restored'][0]['prev'] == ['a']
    if committed:
        assert reconciled.status == 'executed'
        assert undo['deletions'][0]['phase'] == 'complete' and undo['backups']
    else:
        assert reconciled.status == 'delete_failed'
        assert undo['deletions'][0]['phase'] == 'failed'
        assert undo['deletions'][0]['confirmed_present'] is True
        # Reconciling never replays delete automatically.
        reconcile_deletion(store, action.id, {iid: client}, 3.0)
        assert attempts == ['SOURCE']


def test_apply_succeeds_locally_even_when_provider_is_disconnected(merge, store, monkeypatch):
    iid, keep, other, client = merge(['a'], ['b', 'c'])
    monkeypatch.setattr(client, 'get_playlist', lambda *a, **kw: (_ for _ in ()).throw(ConnectionError('offline')))
    monkeypatch.setattr(client, 'add_playlist_items', lambda *a, **kw: (_ for _ in ()).throw(ConnectionError('offline')))
    monkeypatch.setattr(client, 'delete_playlist', lambda *a, **kw: (_ for _ in ()).throw(ConnectionError('offline')))
    app = create_app(store, lambda: {}, now_fn=lambda: 2, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as web:
        ids = f'{keep},{other}'
        assert web.get(f'/merge?ids={ids}').status_code == 200
        complete_merge_update(web, f'/merge/update?ids={ids}', data={'field': 'sort', 'value': 'alpha'})
        response = web.post(f'/merge/apply?ids={ids}')
    assert response.status_code == 200 and response.headers.get('HX-Redirect')
    assert [e['primary_video_id'] for e in store.playlists.device_playlist(keep)['entries']] == ['a', 'b', 'c']
    assert store.playlists.get_playlist(other) is None
    assert store.actions.get_draft(ids) is None
    action, = [a for a in store.actions.get_actions() if a.kind == 'apply_merge']
    assert action.status == 'delete_pending'
    assert queued_playlist_deletions(store) == [action.id]
