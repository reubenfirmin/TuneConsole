"""The forward merge uses the editor's sequence and verifies it before deletion."""
import json
import re
from tests.web_support import complete_merge_update

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient, _track
from yt_playlist.library import executor, undo_capture
from yt_playlist.library.playlist_undo import undo_action
from yt_playlist.web.app import create_app


class MergeClient(FakeClient):
    def add_playlist_items(self, playlistId, videoIds, *, duplicates=False):
        start = len(self._tracks.get(playlistId, []))
        result = super().add_playlist_items(playlistId, videoIds, duplicates=duplicates)
        tracks = self._tracks[playlistId]
        for index in range(start, len(tracks)):
            # Remote handles identify occurrences, including a repeated song restored by Undo.
            tracks[index] = {**tracks[index], "setVideoId": f"{playlistId}-added-{len(self.added)}-{index}"}
        result["playlistEditResults"] = [
            {"videoId": track["videoId"], "setVideoId": track["setVideoId"]}
            for track in tracks[start:]]
        return result


@pytest.fixture
def merge(store, monkeypatch, tmp_path):
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    monkeypatch.setattr(executor, "_capture_post", lambda *a, **kw:
                        undo_capture.capture_post(*a, **kw, sleep=lambda _: None))
    iid = store.accounts.upsert_account("Main", None, True)

    def setup(before, source):
        client = MergeClient(tracks={name: [_track(v, v.upper(), "Artist", set_video_id=f"{name}-{i}")
                                           for i, v in enumerate(videos)]
                                    for name, videos in (("KEEP", before), ("SOURCE", source))})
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
    assert [t["videoId"] for t in client._tracks["KEEP"]] == desired
    assert result["deleted"] == ["Source"]
    action = store.actions.get_actions()[0]
    entry = json.loads(action.undo_json)["restored"][0]
    assert entry["prev"] == before and entry["post"] == desired
    assert entry["post_state"]["videos"] == desired
    undo_action(store, action.id, {iid: client}, 3)
    assert [t["videoId"] for t in client._tracks["KEEP"]] == before


def test_merge_undo_preserves_a_later_local_keeper_edit(merge, store):
    iid, keep, source, client = merge(["a"], ["b"])
    executor.apply_result(store, {iid: client}, [keep, source], ["a", "b"], keep, 2)
    action = store.actions.get_actions()[0]
    store.playlists.append_video_tracks(keep, [_track("c", "C", "Artist")])

    with pytest.raises(ValueError, match="local edits were preserved"):
        undo_action(store, action.id, {iid: client}, 3)
    assert [t["videoId"] for t in client._tracks["KEEP"]] == ["a"]
    assert [item['source_type'] for item in
            store.playlists.repository.mirror_state(keep)['entries']] == ['youtube', 'youtube', 'youtube']
    assert [item['video_id'] for item in
            store.playlists.repository.mirror_state(keep)['entries']] == ["a", "b", "c"]
    assert len(client.created) == 1
    with pytest.raises(ValueError, match="local edits were preserved"):
        undo_action(store, action.id, {iid: client}, 4)
    assert len(client.created) == 1


@pytest.mark.parametrize("response", [False, "STATUS_FAILED", None, "STATUS_SUCCEEDED"])
def test_rejected_or_silent_moves_cannot_publish_success_or_delete_sources(merge, store, monkeypatch, response):
    iid, keep, other, client = merge(["d", "c", "b", "a"], ["a", "b", "c", "d"])

    def no_move(playlist, **kwargs):
        client.edited.append((playlist, kwargs))
        return response

    monkeypatch.setattr(client, "edit_playlist", no_move)
    with pytest.raises(ValueError, match="position change|verify the merged playlist order"):
        executor.apply_result(store, {iid: client}, [keep, other], ["a", "b", "c", "d"], keep, 2)
    assert not client.deleted and store.playlists.get_playlist(other) is not None
    action = store.actions.get_actions()[0]
    assert json.loads(action.params_json)["partial"]
    assert json.loads(action.undo_json)["restored"][0]["post_state"] is None
    if response != "STATUS_SUCCEEDED":
        assert len(client.edited) == 1


def test_ordering_uses_handles_from_post_membership_readback(merge, store, monkeypatch):
    iid, keep, other, client = merge(["a", "c"], ["a", "b", "c"])
    read = client.get_playlist
    refreshed = False

    def current_handles(playlist, **kwargs):
        nonlocal refreshed
        if playlist == "KEEP" and client.added and not refreshed:
            for index, track in enumerate(client._tracks["KEEP"]):
                track["setVideoId"] = f"current-{index}"
            refreshed = True
        return read(playlist, **kwargs)

    monkeypatch.setattr(client, "get_playlist", current_handles)
    executor.apply_result(store, {iid: client}, [keep, other], ["a", "b", "c"], keep, 2)
    assert client.edited
    for _, kwargs in client.edited:
        move = kwargs["moveItem"]
        assert all(handle.startswith("current-") for handle in (move if isinstance(move, tuple) else [move]))


def test_skipped_addition_keeps_confirmed_order_but_cannot_authorize_source_deletion(merge, store, monkeypatch):
    iid, keep, other, client = merge(["b", "a"], ["a", "missing", "b"])
    monkeypatch.setattr(client, "add_playlist_items", lambda *a, **kw: {"status": "STATUS_FAILED"})
    with pytest.raises(ValueError, match="missing 1 required"):
        executor.apply_result(store, {iid: client}, [keep, other], ["a", "missing", "b"], keep, 2)
    assert [t["videoId"] for t in client._tracks["KEEP"]] == ["a", "b"]
    assert not client.deleted
    action = store.actions.get_actions()[0]
    assert json.loads(action.params_json)["skipped"] == 1
    assert json.loads(action.undo_json)["restored"][0]["post"] == ["a", "b"]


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
        assert [t["videoId"] for t in client._tracks["KEEP"]] == shown
        assert store.actions.get_draft(ids) is None


def test_apply_recovers_partial_add_without_repeating_completed_items(merge, store, monkeypatch):
    iid, keep, other, client = merge(['a'], ['b', 'c'])
    add = client.add_playlist_items
    calls = []

    def interrupted(playlist, videos, **kwargs):
        calls.append(list(videos))
        if len(calls) == 1:
            add(playlist, videos[:1], **kwargs)
            raise TimeoutError('lost after one addition')
        return add(playlist, videos, **kwargs)

    monkeypatch.setattr(client, 'add_playlist_items', interrupted)
    app = create_app(store, lambda: {iid: client}, now_fn=lambda: 2, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as web:
        ids = f'{keep},{other}'
        web.get(f'/merge?ids={ids}')
        complete_merge_update(web, f'/merge/update?ids={ids}', data={'field': 'sort', 'value': 'alpha'})
        response = web.post(f'/merge/apply?ids={ids}')
    assert response.status_code == 200 and response.headers.get('HX-Redirect')
    assert calls == [['b', 'c'], ['c']]
    assert [t['videoId'] for t in client._tracks['KEEP']] == ['a', 'b', 'c']
    assert client.deleted == ['SOURCE'] and store.playlists.get_playlist(other) is None
    actions = [a for a in store.actions.get_actions() if a.kind == 'apply_merge']
    assert len(actions) == 1
    entry = json.loads(actions[0].undo_json)['restored'][0]
    assert entry['prev'] == ['a'] and entry['post'] == ['a', 'b', 'c']
    assert json.loads(actions[0].params_json)['added'] == 2
    undo_action(store, actions[0].id, {iid: client}, 3)
    assert [t['videoId'] for t in client._tracks['KEEP']] == ['a']


@pytest.mark.parametrize('committed', [False, True])
def test_apply_reconciles_a_lost_deletion_receipt_itself(merge, store, monkeypatch, committed):
    iid, keep, other, client = merge(['a'], ['a', 'b'])
    delete = client.delete_playlist
    attempts = []

    def lost_receipt(playlist):
        attempts.append(playlist)
        if committed or len(attempts) > 1:
            delete(playlist)
        raise TimeoutError('deleted but response lost')

    monkeypatch.setattr(client, 'delete_playlist', lost_receipt)
    app = create_app(store, lambda: {iid: client}, now_fn=lambda: 2, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as web:
        ids = f'{keep},{other}'
        web.get(f'/merge?ids={ids}')
        response = web.post(f'/merge/apply?ids={ids}')
    assert response.status_code == 200 and response.headers.get('HX-Redirect')
    assert client.deleted == ['SOURCE']
    assert len(attempts) == (1 if committed else 2)
    assert store.playlists.get_playlist(other) is None and store.actions.get_draft(ids) is None
    action, = [a for a in store.actions.get_actions() if a.kind == 'apply_merge']
    undo = json.loads(action.undo_json)
    assert undo['restored'][0]['prev'] == ['a']
    assert undo['deletions'][0]['phase'] == 'complete' and undo['backups']


def test_apply_can_continue_after_disconnect_and_editor_reload(merge, store, monkeypatch):
    from functools import partial
    from yt_playlist.library import playlist_snapshot
    from yt_playlist.util.retry import with_retry

    iid, keep, other, client = merge(['a'], ['b', 'c'])
    read, add = client.get_playlist, client.add_playlist_items
    disconnected = False
    calls = []
    monkeypatch.setattr(playlist_snapshot, 'with_retry', partial(with_retry, sleep=lambda _: None))

    def unavailable(*args, **kwargs):
        if disconnected:
            raise ConnectionError('disconnected')
        return read(*args, **kwargs)

    def interrupted(playlist, videos, **kwargs):
        nonlocal disconnected
        calls.append(list(videos))
        if len(calls) == 1:
            add(playlist, videos[:1], **kwargs)
            disconnected = True
            raise TimeoutError('lost response')
        return add(playlist, videos, **kwargs)

    monkeypatch.setattr(client, 'get_playlist', unavailable)
    monkeypatch.setattr(client, 'add_playlist_items', interrupted)
    app = create_app(store, lambda: {iid: client}, now_fn=lambda: 2, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as web:
        ids = f'{keep},{other}'
        web.get(f'/merge?ids={ids}')
        complete_merge_update(web, f'/merge/update?ids={ids}', data={'field': 'sort', 'value': 'alpha'})
        draft = store.actions.get_draft(ids)
        response = web.post(f'/merge/apply?ids={ids}')
        assert response.status_code == 503 and not response.content
        assert not client.deleted and store.playlists.get_playlist(other)
        action = store.actions.merge_attempt(draft.id)
        backup = json.loads(action.undo_json)['restored'][0]['backup']
        disconnected = False
        page = web.get(f'/merge?ids={ids}')
        assert "Apply isn't confirmed" not in page.text and 'A backup of any deleted playlist' not in page.text
        assert store.actions.get_draft(ids).revision == draft.revision
        response = web.post(f'/merge/apply?ids={ids}')
    assert response.status_code == 200 and calls == [['b', 'c'], ['c']]
    assert client.deleted == ['SOURCE']
    resumed = store.actions.get_action(action.id)
    entry = json.loads(resumed.undo_json)['restored'][0]
    assert entry['prev'] == ['a'] and entry['backup'] == backup
    assert len([a for a in store.actions.get_actions() if a.kind == 'apply_merge']) == 1


def test_merge_preserves_occurrences_with_changed_sources_and_playback_substitutes(merge, store, monkeypatch):
    iid, keep, other, client = merge(['old', 'b'], ['b', 'c'])
    client._tracks['KEEP'][0]['videoId'] = 'current'
    add = client.add_playlist_items
    read = client.get_playlist
    lagging = 0

    def substituted(playlist, videos, **kwargs):
        nonlocal lagging
        result = add(playlist, videos, **kwargs)
        for track in client._tracks[playlist]:
            if track['videoId'] == 'c':
                track.update(videoId='playable-c', playlistVideoId='c')
        lagging = 1
        raise TimeoutError('lost acknowledgement')

    def transient_count(playlist, **kwargs):
        nonlocal lagging
        detail = read(playlist, **kwargs)
        if playlist == 'KEEP' and lagging:
            lagging -= 1
            detail['trackCount'] += 1
        return detail

    monkeypatch.setattr(client, 'add_playlist_items', substituted)
    monkeypatch.setattr(client, 'get_playlist', transient_count)
    executor.apply_result(store, {iid: client}, [keep, other], ['old', 'b', 'c'], keep, 2)
    assert client.added == [('KEEP', ['c'])]
    assert client.deleted == ['SOURCE']
    assert [t.get('playlistVideoId') or t['videoId'] for t in client._tracks['KEEP']] == ['current', 'b', 'c']


@pytest.mark.parametrize('saved_readback', [False, True])
def test_completed_merge_undo_removes_a_playback_substitute_by_its_saved_item_id(
        merge, store, monkeypatch, saved_readback):
    iid, keep, other, client = merge(['a', 'b'], ['b', 'c'])
    read = client.get_playlist
    def substituted(playlist, **kwargs):
        detail = read(playlist, **kwargs)
        if playlist == 'KEEP':
            detail['tracks'] = [dict(track, videoId='playable-c', playlistVideoId='c')
                                if track['videoId'] == 'c' else track for track in detail['tracks']]
        return detail
    monkeypatch.setattr(client, 'get_playlist', substituted)
    executor.apply_result(store, {iid: client}, [keep, other], ['a', 'b', 'c'], keep, 2)
    action = store.actions.get_actions()[0]
    entry = json.loads(action.undo_json)['restored'][0]
    assert entry['post'] == ['a', 'b', 'playable-c']
    added_handle = client._tracks['KEEP'][-1]['setVideoId']
    if saved_readback:
        monkeypatch.setattr(client, 'get_playlist', read)
    undo_action(store, action.id, {iid: client}, 3)
    assert [t['videoId'] for t in client._tracks['KEEP']] == ['a', 'b']
    assert [row[1] for row in store.playlists.get_playlist_tracks_with_meta(keep)] == ['a', 'b']
    assert client.removed[-1][1][0]['setVideoId'] == added_handle
    assert store.actions.get_action(action.id).status == 'undone'
