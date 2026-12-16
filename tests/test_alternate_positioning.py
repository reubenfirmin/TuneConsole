"""#40: alternate placement must survive YouTube indexing lag and failed moves."""
import json
from functools import partial
from unittest.mock import ANY, Mock

import pytest

from tests.conftest import FakeClient, _track
from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import (
    bounded_consumer_schema, native_sql_calls, reuse_reporting_reader, without_query_timing,
)
from yt_playlist.core import migrations
from yt_playlist.repos import schema_inspection
from yt_playlist.composition.store import Store
from yt_playlist.library import executor, playlist_commands
from yt_playlist.controllers.youtube import playlist_positions
from tests import sync_support as sync


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema):
    return _pristine_empty_schema


@pytest.fixture(autouse=True)
def placement_vocabulary(monkeypatch):
    from tests.genre_catalog_support import bound_catalog

    # Placement and populated reopen keep their real SQL and validators; genre
    # curation is a completed lower input unrelated to remote playlist order.
    bound_catalog(monkeypatch, entries=())


class LaggingClient(FakeClient):
    hidden_reads = 0
    return_handles = True
    fail_moves = False

    def get_playlist(self, playlistId, limit=100):
        result = super().get_playlist(playlistId, limit)
        if self.hidden_reads:
            self.hidden_reads -= 1
            result["tracks"] = [t for t in result["tracks"] if not t["videoId"].startswith("alt")]
        return result

    def add_playlist_items(self, playlistId, videoIds):
        result = super().add_playlist_items(playlistId, videoIds)
        return result if self.return_handles else "STATUS_SUCCEEDED"

    def edit_playlist(self, playlistId, **kw):
        if self.fail_moves:
            raise RuntimeError("YouTube temporarily rejected the move")
        return super().edit_playlist(playlistId, **kw)


def seed(store, *, completed_catalog=False):
    iid = store.accounts.upsert_account("main", None, True)
    tracks = [_track(vid, title, "Artist", set_video_id="set_" + vid)
              for vid, title in (("anchor", "Original"), ("next", "Next"),
                                 ("alt1", "Alternate one"), ("alt2", "Alternate two"))]
    if completed_catalog:
        items = [dict(key=t['title'].lower() + '|artist', video_id=t['videoId'],
                      title=t['title'], artist='Artist', album='Alb', duration_s=200)
                 for t in tracks]
        seed_publication_subjects(store, items, unowned={item['key'] for item in items[2:]})
        videos = [track['videoId'] for track in tracks[:2]]
        entries = store.tracks.track_ids_for_videos(videos)
        tids = [entries[video] for video in videos]
    else:
        tids = [store.tracks.upsert_track(t["videoId"], t["title"], "Artist", "Alb", 200) for t in tracks[:2]]
    pid = store.playlists.publish_playlist_snapshot(
        iid, "PL", "Mix", tids, 1, expected_revision=0,
        remote_items=[{"video_id": track["videoId"], "handle": track["setVideoId"]}
                      for track in tracks[:2]])
    client = LaggingClient(playlists=[{"playlistId": "PL", "title": "Mix"}],
                           tracks={"PL": tracks[:2]}, catalog={t["videoId"]: t for t in tracks})
    chosen = [{"videoId": t["videoId"], "title": t["title"], "artist": "Artist", "duration": 200}
              for t in tracks[2:]]
    return iid, pid, client, chosen


def local(store, pid):
    return [t["video_id"] for t in store.charts.playlist_tracks_detail(pid)]


def remote(client):
    return [t["videoId"] for t in client._tracks["PL"]]


def keep_known_track(store, video_id, *args, library=True, **kwargs):
    entry = store.tracks.track_ids_for_videos([video_id])[video_id]
    if library:
        store.tracks.repository.add_library_membership(entry, now=None)
    return entry


@pytest.fixture
def completed_placement_catalog(store, monkeypatch, native_sql_calls, without_query_timing):
    inputs = seed(store, completed_catalog=True)

    monkeypatch.setattr(store.tracks, 'upsert_track', partial(keep_known_track, store))
    retry = playlist_positions.with_retry
    monkeypatch.setattr(playlist_positions, 'with_retry',
                        lambda fn, **kwargs: retry(fn, **kwargs, sleep=lambda delay: None))
    return inputs


@pytest.mark.parametrize("return_handles", [True, False])
def test_add_positions_multiple_alternates_despite_lag(store, return_handles):
    _, pid, client, chosen = seed(store)
    client.return_handles = return_handles
    client.hidden_reads = 1 if not return_handles else 100
    result = playlist_commands.add_tracks_to_playlist(store, pid, chosen, client, 100, after_video_id="anchor")
    if return_handles:
        # Handles do not make an incomplete playlist read safe for a move.
        assert result["position_pending"] == 1
        assert local(store, pid) == ["anchor", "alt1", "alt2", "next"]
        assert remote(client) == ["anchor", "next", "alt1", "alt2"]
        client.hidden_reads = 0
        assert playlist_positions.retry_insertions(store, pid, client, 101) == 0
    else:
        assert result["position_pending"] == 0
    assert local(store, pid) == remote(client) == ["anchor", "alt1", "alt2", "next"]
    assert store.actions.get_actions()[0].status == "executed"
    assert client.added == [("PL", ["alt1", "alt2"])]


@pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')
def test_pending_move_survives_restart_and_sync_without_adding_again(tmp_path, consumer_store, monkeypatch):
    retry = playlist_positions.with_retry
    monkeypatch.setattr(playlist_positions, 'with_retry',
                        lambda fn, **kwargs: retry(fn, **kwargs, sleep=lambda delay: None))
    path = str(tmp_path / "library.db")
    store = consumer_store(path)
    with reuse_reporting_reader(store, monkeypatch):
        iid, pid, client, chosen = seed(store, completed_catalog=True)
        monkeypatch.setattr(store.tracks, 'upsert_track', partial(keep_known_track, store))
        client.return_handles = False
        client.hidden_reads = 100
        result = playlist_commands.add_tracks_to_playlist(store, pid, chosen, client, 100, after_video_id="anchor")
        assert result["position_pending"] == 1
        assert local(store, pid) == ["anchor", "alt1", "alt2", "next"]
        assert remote(client) == ["anchor", "next", "alt1", "alt2"]
        action = store.actions.get_actions()[0]
        assert action.status == "pending"
        assert json.loads(action.plan_json)["after_video_id"] == "anchor"
    store.conn.close()

    store = Store(path)
    try:
        # Reopen the real populated file and retain ordinary startup admission.
        # Reuse table observations while the same connection reconciles it.
        with schema_inspection.reuse_tables(store.conn), reuse_reporting_reader(store, monkeypatch):
            admitted = Mock(return_value=False)
            with monkeypatch.context() as startup:
                # Schema admission is a completed lower input. Reopen, repair,
                # repository binding and the persisted pending action stay real.
                startup.setattr(migrations, 'migrate', admitted)
                store.init_schema()
            admitted.assert_called_once_with(store.conn, prepare_change=ANY)
            # The same four completed catalog subjects are reconciled on every
            # remote read. Placement owns membership/order, not metadata ingest.
            monkeypatch.setattr(store.tracks, 'upsert_track', partial(keep_known_track, store))
            # A sync during the lag must preserve the requested tracks and their pending move.
            sync.sync_identity(store, iid, client, 101)
            assert local(store, pid) == ["anchor", "alt1", "alt2", "next"]
            assert store.actions.get_action(action.id).status == "pending"
            client.hidden_reads = 0
            sync.sync_identity(store, iid, client, 102)
            assert local(store, pid) == remote(client) == ["anchor", "alt1", "alt2", "next"]
            assert store.actions.get_action(action.id).status == "executed"
            sync.refresh_playlist(store, iid, client, "PL", "Mix", 103)
            assert local(store, pid) == remote(client)
            assert client.added == [("PL", ["alt1", "alt2"])]
    finally:
        store.conn.close()


def test_failed_move_remains_pending_until_targeted_refresh(store):
    iid, pid, client, chosen = seed(store)
    client.fail_moves = True
    result = playlist_commands.add_tracks_to_playlist(store, pid, chosen, client, 100, after_video_id="anchor")
    assert result["position_pending"] == 1
    assert store.actions.get_actions()[0].status == "pending"
    client.fail_moves = False
    sync.refresh_playlist(store, iid, client, "PL", "Mix", 101)
    assert local(store, pid) == remote(client) == ["anchor", "alt1", "alt2", "next"]
    assert store.actions.get_actions()[0].status == "executed"
    assert client.added == [("PL", ["alt1", "alt2"])]


@pytest.mark.parametrize("partial", [
    {"continuation": "next"}, {"continuations": ["next"]}, {"trackCount": 4},
])
def test_partial_read_cannot_complete_pending_move_or_replace_its_cached_order(store, monkeypatch, partial):
    iid, pid, client, chosen = seed(store)
    client.fail_moves = True
    assert playlist_commands.add_tracks_to_playlist(store, pid, chosen, client, 100,
                                           after_video_id="anchor")["position_pending"] == 1
    action, = store.actions.get_actions()
    client.fail_moves = False
    read = client.get_playlist
    # Seeing only the anchor used to look like an already-correct append at the
    # end, clearing the pending action without ever moving the remote songs.
    monkeypatch.setattr(client, "get_playlist", lambda *a, **kw: {
        "tracks": [client._tracks["PL"][0]], **partial})
    assert playlist_positions.retry_insertions(store, pid, client, 101, attempts=1) == 1
    assert store.actions.get_action(action.id).status == "pending"
    assert client.edited == []
    before = store.playlists.get_playlist(pid)
    result = sync.sync_identity(store, iid, client, 102)
    assert result["resources"]["playlists"]["status"] == "partial"
    assert store.playlists.get_playlist(pid) == before
    assert store.actions.get_action(action.id).status == "pending"
    assert local(store, pid) == ["anchor", "alt1", "alt2", "next"]
    assert remote(client) == ["anchor", "next", "alt1", "alt2"]
    monkeypatch.setattr(client, "get_playlist", read)
    sync.sync_identity(store, iid, client, 103)
    assert store.actions.get_action(action.id).status == "executed"
    assert local(store, pid) == remote(client) == ["anchor", "alt1", "alt2", "next"]
    assert client.added == [("PL", ["alt1", "alt2"])]


def test_missing_successor_handle_does_not_move_alternates_to_end(store):
    _, pid, client, chosen = seed(store)
    client._tracks["PL"][1].pop("setVideoId")
    result = playlist_commands.add_tracks_to_playlist(store, pid, chosen, client, 100, after_video_id="anchor")
    assert result["position_pending"] == 1
    assert client.edited == []
    assert store.actions.get_actions()[0].status == "pending"


def test_last_track_anchor_needs_no_move(store):
    _, pid, client, chosen = seed(store)
    result = playlist_commands.add_tracks_to_playlist(store, pid, chosen, client, 100, after_video_id="next")
    assert result["position_pending"] == 0
    assert local(store, pid) == remote(client) == ["anchor", "next", "alt1", "alt2"]
    assert client.edited == []


@pytest.mark.parametrize("edit", ["remove", "reorder"])
def test_later_explicit_edit_cancels_pending_placement(store, edit):
    iid, pid, client, chosen = seed(store)
    client.fail_moves = True
    playlist_commands.add_tracks_to_playlist(store, pid, chosen, client, 100, after_video_id="anchor")
    action = store.actions.get_actions()[0]
    assert action.status == "pending"
    client.fail_moves = False
    if edit == "remove":
        playlist_commands.remove_track(store, pid, "alt1", client, 101)
        expected = ["anchor", "next", "alt2"]
    else:
        playlist_commands.reorder_track(store, pid, "alt1", "anchor", client, 101)
        expected = ["alt1", "anchor", "next", "alt2"]
    sync.refresh_playlist(store, iid, client, "PL", "Mix", 102)
    assert local(store, pid) == remote(client) == expected
    assert store.actions.get_action(action.id).status == "cancelled"


def test_merge_removal_then_undo_and_sync_never_resume_the_old_placement(
        store, monkeypatch, tmp_path, completed_placement_catalog):
    from yt_playlist.library.playlist_undo import undo_action

    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid, pid, client, chosen = completed_placement_catalog
    client.fail_moves = True
    playlist_commands.add_tracks_to_playlist(store, pid, chosen, client, 100, after_video_id="anchor")
    placement = store.actions.get_actions()[0]
    before_local = local(store, pid)
    before_remote = remote(client)
    other = store.playlists.upsert_playlist(iid, "OTHER", "Other", 0, "", 1)
    client._tracks["OTHER"] = []
    executor.apply_result(store, {iid: client}, [pid, other], ["anchor", "next"], pid, 101)
    merge_action = store.actions.get_actions()[0]
    assert store.actions.get_action(placement.id).status == "cancelled"
    client.fail_moves = False
    for refresh in (lambda: sync.refresh_playlist(store, iid, client, "PL", "Mix", 102),
                    lambda: sync.sync_identity(store, iid, client, 103)):
        refresh()
        assert local(store, pid) == ["anchor", "next"]
        assert remote(client) == before_remote
        assert client.edited == []
    undo_action(store, merge_action.id, {iid: client}, 104)
    sync.refresh_playlist(store, iid, client, "PL", "Mix", 105)
    assert local(store, pid) == before_local
    assert remote(client) == before_remote
    assert client.edited == []
    assert store.actions.get_action(placement.id).status == "cancelled"
    assert store.actions.get_action(merge_action.id).status == "undone"


def test_undo_of_untracked_merge_cancels_placement_and_preserves_local_conflict(store, monkeypatch, tmp_path):
    from yt_playlist.library.playlist_undo import undo_action
    from yt_playlist.library.undo_conflicts import playlist_state

    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid, pid, client, chosen = seed(store)
    client.fail_moves = True
    playlist_commands.add_tracks_to_playlist(store, pid, chosen, client, 100, after_video_id="anchor")
    placement = store.actions.get_actions()[0]
    before = remote(client)
    # An untracked remote edit leaves the pending local order distinct from
    # the remote baseline. Undo must not silently replace that local choice.
    client._tracks["PL"] = client._tracks["PL"][:2]
    post = playlist_state(client.get_playlist("PL", limit=None))
    aid = store.actions.record_action("apply_merge", "{}", "{}", "executed", json.dumps({
        "restored": [{"ytm": "PL", "identity": iid, "prev": before,
                      "post": post["videos"], "post_state": post}],
    }), 101)
    client.fail_moves = False
    with pytest.raises(ValueError, match="local edits were preserved"):
        undo_action(store, aid, {iid: client}, 102)
    assert local(store, pid) == ["anchor", "alt1", "alt2", "next"]
    assert remote(client) == before
    assert store.actions.get_action(placement.id).status == "cancelled"
    sync.refresh_playlist(store, iid, client, "PL", "Mix", 103)
    assert local(store, pid) == ["anchor", "alt1", "alt2", "next"]


@pytest.mark.parametrize("failed", [False, True])
def test_cancelled_in_flight_retry_cannot_resurrect_local_membership(store, monkeypatch, failed):
    _, pid, client, chosen = seed(store)
    client.fail_moves = True
    playlist_commands.add_tracks_to_playlist(store, pid, chosen, client, 100, after_video_id="anchor")
    placement = store.actions.get_actions()[0]
    ids = store.tracks.track_ids_for_videos(["anchor", "next"])

    def superseded(*args):
        playlist_positions.cancel_insertions(store, pid, 101)
        store.playlists.set_playlist_tracks(pid, [ids["anchor"], ids["next"]])
        if failed:
            raise RuntimeError("old move failed after the newer edit")

    monkeypatch.setattr(playlist_positions, "_move", superseded)
    monkeypatch.setattr(playlist_positions, "with_retry", lambda fn, **kwargs: fn())
    assert playlist_positions.retry_insertions(store, pid, client, 102, attempts=1) == 0
    assert local(store, pid) == ["anchor", "next"]
    assert store.actions.get_action(placement.id).status == "cancelled"
