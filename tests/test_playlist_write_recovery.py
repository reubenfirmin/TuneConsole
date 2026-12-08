"""An uncertain write must never be replayed or reported as a rejected occurrence."""
import pytest
from tests.web_consumer_support import install_routes, route_schema, route_store
from yt_playlist.library import playlist_creation
from yt_playlist.library import generated_acquisition as playlist_generated

from yt_playlist.library.playlist_writes import add_items, add_items_resilient, PlaylistAddUncertain


class Client:
    def __init__(self, videos=(), outcomes=()):
        self.tracks = [{"videoId": v, "setVideoId": f"old-{i}"} for i, v in enumerate(videos)]
        self.outcomes = iter(outcomes)
        self.calls = []
        self.incomplete = False

    def get_playlist(self, playlist_id, limit=None):
        return {"tracks": list(self.tracks),
                "trackCount": len(self.tracks) + int(self.incomplete)}

    def add_playlist_items(self, playlist_id, videos, **kwargs):
        self.calls.append((list(videos), kwargs))
        delivered, result = next(self.outcomes)
        for video in delivered:
            self.tracks.append({"videoId": video, "setVideoId": f"new-{len(self.tracks)}"})
        if isinstance(result, Exception):
            raise result
        return result


def test_lost_response_after_commit_is_confirmed_without_replay():
    client = Client(outcomes=[(["a", "b"], TimeoutError())])
    handles = {}
    assert add_items(client, "PL", ["a", "b"], handles) == (2, [])
    assert len(client.calls) == 1
    assert handles == {"a": "new-0", "b": "new-1"}


def test_partial_unknown_outcome_is_not_skipped_or_replayed():
    client = Client(outcomes=[(["a"], TimeoutError())])
    with pytest.raises(PlaylistAddUncertain) as failure:
        add_items(client, "PL", ["a", "b"])
    assert failure.value.confirmed == ("a",)
    assert failure.value.skipped == ()
    assert failure.value.uncertain == ("b",)
    assert len(client.calls) == 1


def test_rejected_batch_retries_only_missing_items_and_retains_rejections():
    client = Client(outcomes=[(["a"], "STATUS_FAILED"), (["b"], "STATUS_SUCCEEDED"),
                              ([], "STATUS_FAILED")])
    assert add_items(client, "PL", ["a", "b", "c"]) == (2, ["c"])
    assert [call[0] for call in client.calls] == [["a", "b", "c"], ["b"], ["c"]]


def test_duplicate_occurrence_recovery_uses_baseline_counts_and_new_handle():
    client = Client(["a"], outcomes=[(["a"], TimeoutError())])
    handles = {}
    assert add_items(client, "PL", ["a"], handles) == (1, [])
    assert client.calls == [(["a"], {"duplicates": True})]
    assert handles == {"a": "new-1"}


def test_stale_complete_read_does_not_authorize_an_ambiguous_retry():
    client = Client(["a"], outcomes=[([], TimeoutError())])
    with pytest.raises(PlaylistAddUncertain):
        add_items(client, "PL", ["a"])
    assert len(client.calls) == 1


def test_incomplete_readback_blocks_fallback_and_optimistic_success():
    client = Client(outcomes=[([], "STATUS_FAILED")])
    # A known new destination can be written before it is readable, but recovery still needs
    # complete contents. A partial response is never evidence for an individual retry.
    client.incomplete = True
    with pytest.raises(PlaylistAddUncertain):
        add_items(client, "PL", ["a"], prior_tracks=[])
    assert len(client.calls) == 1


def test_uncertain_later_batch_retains_earlier_confirmed_accounting():
    client = Client(outcomes=[(["a"], "STATUS_SUCCEEDED"), ([], TimeoutError())])
    with pytest.raises(PlaylistAddUncertain) as failure:
        add_items_resilient(client, "PL", ["a", "b"], batch_size=1)
    assert failure.value.confirmed == ("a",)
    assert failure.value.uncertain == ("b",)


def test_uncertain_cross_account_move_keeps_full_local_membership_and_undo(store, monkeypatch):
    from tests.conftest import FakeClient, _track
    from yt_playlist.library import executor

    source_identity = store.accounts.upsert_account("Source", None, True)
    target_identity = store.accounts.upsert_account("Target", None, False)
    tracks = [_track("v1", "One", "Artist"), _track("v2", "Two", "Artist")]
    tracks[0].update({"artists": [{"name": "Artist", "id": "UC-artist"},
                                   {"name": "Guest", "id": "UC-guest"}],
                      "album": {"name": "Release", "id": "MPRE-release"},
                      "video_type": "MUSIC_VIDEO_TYPE_ATV"})
    tids = [store.tracks.upsert_track(t["videoId"], t["title"], "Artist", None, 200)
            for t in tracks]
    source = store.playlists.upsert_playlist(source_identity, "SOURCE", "Original", 2, "", 1)
    store.playlists.set_playlist_tracks(source, tids)
    source_client = FakeClient(tracks={"SOURCE": tracks})
    destination = FakeClient(catalog={t["videoId"]: t for t in tracks})
    original_add = destination.add_playlist_items
    calls = []

    def partial_commit(playlist_id, videos, **kwargs):
        calls.append(list(videos))
        original_add(playlist_id, videos[:1])
        raise TimeoutError("The response was lost after one occurrence was committed")

    monkeypatch.setattr(destination, "add_playlist_items", partial_commit)
    with pytest.raises(PlaylistAddUncertain) as failure:
        executor.copy_or_move_playlist(store, source, target_identity, source_client,
                                      destination, 10, delete_source=True)
    assert calls == [["v1", "v2"]]
    assert failure.value.confirmed == ("v1",)
    assert failure.value.uncertain == ("v2",)
    assert failure.value.snapshot["tracks"][0]["artists"][0]["id"] == "UC-artist"
    assert not source_client.deleted
    assert store.playlists.get_playlist(source) is not None
    created = next((p for p in store.playlists.get_playlists()
                    if p.provider_playlist_id == failure.value.playlist_id), None)
    assert created is not None, "The partially populated remote playlist must stay visible locally"
    assert store.playlists.get_playlist_track_ids(created.id) == tids
    observed = store.conn.execute(
        "SELECT artist_browse_id,album_browse_id,video_type FROM track_sources WHERE video_id=?",
        ("v1",)).fetchone()
    assert tuple(observed) == ("UC-artist", "MPRE-release", "MUSIC_VIDEO_TYPE_ATV")
    assert [(credit['credit'], credit['browse_ids']) for credit in store.artists.track_credits(tids[0])] == [
        ("Artist", ["UC-artist"]), ("Guest", ["UC-guest"])]
    assert store.actions.get_actions(), "The new remote playlist must retain an Undo/recovery action"
    import json
    action = store.actions.get_actions()[0]
    undo = json.loads(action.undo_json)
    assert undo["post"]["videos"] == ["v1"]
    assert undo["addition"]["uncertain"] == ["v2"]
    assert json.loads(action.params_json)["added"] == 1


def test_uncertain_batch_distinguishes_later_unattempted_items():
    client = Client(outcomes=[([], TimeoutError())])
    with pytest.raises(PlaylistAddUncertain) as failure:
        add_items_resilient(client, "PL", ["a", "b", "c"], batch_size=1)
    assert failure.value.uncertain == ("a",)
    assert failure.value.unattempted == ("b", "c")
    assert len(client.calls) == 1


def test_partial_merge_does_not_claim_a_concurrent_addition_for_undo(store, monkeypatch):
    import json
    from tests.conftest import FakeClient, _track
    from yt_playlist.library import executor, playlist_undo

    iid = store.accounts.upsert_account('Main', None, True)
    keeper = store.playlists.upsert_playlist(iid, 'KEEP', 'Keeper', 1, '', 1)
    source = store.playlists.upsert_playlist(iid, 'SOURCE', 'Source', 2, '', 1)
    tracks = {v: _track(v, v, 'Artist') for v in ('a', 'b', 'c', 'd')}
    tids = {v: store.tracks.upsert_track(v, v, 'Artist', '', 200) for v in tracks}
    store.playlists.set_playlist_tracks(keeper, [tids['a']])
    store.playlists.set_playlist_tracks(source, [tids['b'], tids['d']])
    client = FakeClient(tracks={'KEEP': [tracks['a']], 'SOURCE': [tracks['b'], tracks['d']]}, catalog=tracks)
    add = client.add_playlist_items

    def partial(playlist, videos, **kwargs):
        add(playlist, videos[:1], **kwargs)
        client._tracks[playlist].append(tracks['c'])  # An independent concurrent edit.
        raise TimeoutError('response lost')

    monkeypatch.setattr(client, 'add_playlist_items', partial)
    with pytest.raises(PlaylistAddUncertain) as caught:
        executor.apply_result(store, {iid: client}, [keeper, source], ['a', 'b', 'd'], keeper, 2)
    assert caught.value.confirmed == ('b',) and caught.value.uncertain == ('d',)
    assert caught.value.skipped == () and caught.value.unattempted == ()
    assert not client.deleted and store.playlists.get_playlist(source)
    assert store.playlists.get_playlist_track_ids(keeper) == [tids[v] for v in ('a', 'b', 'c')]
    action = store.actions.get_actions()[0]
    entry = json.loads(action.undo_json)['restored'][0]
    assert entry['prev'] == ['a'] and entry['post_state'] is None and entry['post'] is None
    writes = (list(client.added), list(client.removed), list(client.edited))
    with pytest.raises(ValueError, match='snapshot could not be verified'):
        playlist_undo.undo_action(store, action.id, {iid: client}, 3)
    assert (client.added, client.removed, client.edited) == writes
    assert [t['videoId'] for t in client._tracks['KEEP']] == ['a', 'b', 'c']


@pytest.mark.parametrize("operation", ["generated", "add_tracks", "merge"])
def test_other_mutation_boundaries_retain_partial_progress(store, monkeypatch, operation):
    import json
    from tests.conftest import FakeClient, _track
    from yt_playlist.library import executor

    identity = store.accounts.upsert_account("Main", None, True)
    tracks = [_track("v1", "One", "Artist"), _track("v2", "Two", "Artist")]
    tids = [store.tracks.upsert_track(t["videoId"], t["title"], "Artist", None, 200) for t in tracks]
    source = store.playlists.upsert_playlist(identity, "SOURCE", "Source", 2, "", 1)
    store.playlists.set_playlist_tracks(source, tids)
    target = store.playlists.upsert_playlist(identity, "TARGET", "Target", 0, "", 1)
    destination = FakeClient(catalog={t["videoId"]: t for t in tracks},
                             albums={"ALBUM": {"title": "Album", "tracks": tracks,
                                               "artists": [{"name": "Artist"}]}})
    original_add = destination.add_playlist_items
    calls = []

    def partial(playlist_id, videos, **kwargs):
        calls.append(list(videos))
        original_add(playlist_id, videos[:1])
        raise TimeoutError()

    monkeypatch.setattr(destination, "add_playlist_items", partial)
    if operation == 'generated':
        result = playlist_generated.create_generated_playlist(store, "Generated", [
            {"video_id": t["videoId"], "title": t["title"], "artist": "Artist", "duration": 200}
            for t in tracks], destination, 10, account_id=identity)
        assert calls == [["v1", "v2"]]
        assert store.playlists.get_playlist_track_ids(result['pid']) == tids
        state = store.playlists.repository.mirror_state(result['pid'])
        assert state['mirror_attempt'] is not None
        assert store.playlists.is_quarantined_playlist(state['playlist_scope_id'])
        return
    with pytest.raises(PlaylistAddUncertain) as failure:
        if operation == "merge":
            executor.apply_result(store, {identity: destination}, [source, target], ["v1", "v2"], target, 10)
        else:
            executor.add_tracks_to_playlist(store, target, [
                {"videoId": t["videoId"], "title": t["title"], "artist": "Artist", "duration": 200}
                for t in tracks], destination, 10)
    assert calls == [["v1", "v2"]]
    retained = next(p for p in store.playlists.get_playlists()
                    if p.provider_playlist_id == failure.value.playlist_id)
    assert store.playlists.get_playlist_track_ids(retained.id) == tids[:1]
    action = store.actions.get_actions()[0]
    assert json.loads(action.params_json)["added"] == 1
    undo = json.loads(action.undo_json)
    addition = undo["restored"][0]["addition"] if operation == "merge" else undo["addition"]
    assert addition["uncertain"] == ["v2"]


@pytest.mark.parametrize('operation', ['album', 'copy_into'])
def test_album_and_copy_into_save_full_local_order_without_provider_write(store, monkeypatch, operation):
    from tests.conftest import FakeClient, _track

    identity = store.accounts.upsert_account('Main', None, True)
    tracks = [_track('v1', 'One', 'Artist'), _track('v2', 'Two', 'Artist')]
    sources = [store.tracks.upsert_track(track['videoId'], track['title'], 'Artist', None, 200)
               for track in tracks]
    source = store.playlists.upsert_playlist(identity, 'SOURCE', 'Source', 2, '', 1)
    store.playlists.set_playlist_tracks(source, sources)
    target = store.playlists.upsert_playlist(identity, 'TARGET', 'Target', 0, '', 1)
    client = FakeClient(albums={'ALBUM': {'title': 'Album', 'tracks': tracks,
                                          'artists': [{'name': 'Artist'}]}})
    def unexpected_write(*args, **kwargs):
        raise AssertionError('Local playlist edits must not write to YouTube')
    monkeypatch.setattr(client, 'create_playlist', unexpected_write)
    monkeypatch.setattr(client, 'add_playlist_items', unexpected_write)

    if operation == 'album':
        result = playlist_creation.create_playlist_from_album(store, 'ALBUM', 'Album', client, 10, identity)
        saved = result['db_pid']
    else:
        playlist_creation.copy_into_playlist(store, [source], target, client, 10)
        saved = target
    assert store.playlists.get_playlist_track_ids(saved) == sources
    assert [item['primary_video_id'] for item in store.playlists.device_playlist(saved)['entries']] == [
        'v1', 'v2']


def test_ordinary_copy_does_not_write_to_youtube(route_store, monkeypatch):
    from fastapi.testclient import TestClient
    from tests.conftest import FakeClient, _track
    from yt_playlist.web.app import create_app

    store = route_store
    install_routes(monkeypatch, 'playlists', 'home_generation', 'actions')
    identity = store.accounts.upsert_account("Main", None, True)
    tracks = [_track("v1", "One", "Artist"), _track("v2", "Two", "Artist")]
    tids = [store.tracks.upsert_track(t["videoId"], t["title"], "Artist", None, 200) for t in tracks]
    source = store.playlists.upsert_playlist(identity, "SOURCE", "Source", 2, "", 1)
    store.playlists.set_playlist_tracks(source, tids)
    destination = FakeClient(catalog={t["videoId"]: t for t in tracks})
    def unexpected_write(*args, **kwargs):
        raise AssertionError('Saving an ordinary playlist must not write to YouTube')

    monkeypatch.setattr(destination, "create_playlist", unexpected_write)
    monkeypatch.setattr(destination, "add_playlist_items", unexpected_write)
    app = create_app(store, lambda: {identity: destination}, now_fn=lambda: 10)
    client = TestClient(app, base_url="http://127.0.0.1")
    response = client.post("/playlists/copy", data={"ids": str(source), "name": "Copy"})
    assert response.status_code == 200
    result = response.json()
    assert result['status'] == 'complete' and result['copy']['added'] == 2
    saved, = (playlist for playlist in store.playlists.get_playlists()
              if playlist.title == 'Copy')
    assert saved.account_id == identity and saved.provider_playlist_id is None
    assert store.playlists.get_playlist_track_ids(saved.id) == tids
    assert store.playlists.get_playlist_track_ids(source) == tids
    assert not destination.created and not destination.added
    assert 'addition(s) remain unconfirmed' not in client.get('/actions').text


def test_http_reconcile_returns_saved_receipt_without_replaying_an_uncertain_mirror(route_store, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    from tests.conftest import FakeClient, _track
    from yt_playlist.web.app import create_app

    store = route_store
    install_routes(monkeypatch, 'home_generation')
    identity = store.accounts.upsert_account('Main', None, True)
    tracks = [_track('v1', 'One', 'Artist'), _track('v2', 'Two', 'Artist')]
    destination = FakeClient(catalog={track['videoId']: track for track in tracks})
    original_add = destination.add_playlist_items
    calls = []

    def partial(playlist_id, videos, **kwargs):
        calls.append(list(videos))
        original_add(playlist_id, videos[:1], **kwargs)
        raise TimeoutError('response lost after the first remote item')

    monkeypatch.setattr(destination, 'add_playlist_items', partial)
    app = create_app(store, lambda: {identity: destination}, now_fn=lambda: 10, background_work=False)
    launch_id = 'lost-reply-1'
    selection = [{'video_id': track['videoId'], 'title': track['title'],
                  'artist': 'Artist', 'duration': 200} for track in tracks]
    with TestClient(app, base_url='http://127.0.0.1') as client:
        save = client.post('/home/generate', data={'name': 'Existing save', 'launch_id': launch_id,
                           'tracks': json.dumps(selection), 'mix_card': '1'},
                           headers={'HX-Request': 'true'})
        assert save.status_code == 200
        assert not save.json().get('rejected'), save.json()
        assert calls == []  # The saved receipt does not wait for provider work.
        saved, = (playlist for playlist in store.playlists.get_playlists()
                  if playlist.title == 'Existing save')
        assert [item['primary_video_id'] for item in store.playlists.device_playlist(saved.id)['entries']] == [
            'v1', 'v2']
        with pytest.raises(TimeoutError, match='response lost'):
            app.state.ctx.work.start_worker(store.playlists.reconcile_mirror,
                args=(saved.id, {identity: destination})).result(10)
        state = store.playlists.repository.mirror_state(saved.id)
        assert state['mirror_attempt'] is not None
        assert len(destination.created) == 1
        remote_id = destination.created[0][0]
        assert [track['videoId'] for track in destination._tracks[remote_id]] == ['v1']
        receipt = app.state.ctx.jobs.latest('mix_save_receipt', launch_id)
        assert receipt is not None and receipt.done
        expected = receipt.result
        assert expected['playlist_url'].endswith(f'/playlist/{saved.id}')
        assert [entry['videoId'] for entry in expected['entries']] == ['v1', 'v2']
        assert client.post('/home/generate/reconcile', data={'launch_id': 'unknown'}).json() is None

        def unexpected_provider_request(*args, **kwargs):
            raise AssertionError('Receipt lookup must not read or replay the uncertain remote write')

        monkeypatch.setattr(destination, 'get_playlist', unexpected_provider_request)
        monkeypatch.setattr(destination, 'add_playlist_items', unexpected_provider_request)
        monkeypatch.setattr(destination, 'create_playlist', unexpected_provider_request)
        store.activity_paused = True
        store.conn.execute('PRAGMA query_only=ON')
        changes = store.conn.total_changes
        try:
            assert client.post('/home/generate/reconcile', data={'launch_id': launch_id}).json() == expected
            assert store.conn.total_changes == changes
        finally:
            store.conn.execute('PRAGMA query_only=OFF')
            store.activity_paused = False
        assert calls == [['v1', 'v2']]
        assert len(destination.created) == 1
        assert [track['videoId'] for track in destination._tracks[remote_id]] == ['v1']
        assert store.playlists.repository.mirror_state(saved.id)['mirror_attempt'] == state['mirror_attempt']
