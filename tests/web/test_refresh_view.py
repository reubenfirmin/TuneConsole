"""#95: a successful playlist-mutating route pings the extension to reload the YTM tab if it's
sitting on that playlist. Covers the per-playlist detail routes (remove-track/add-tracks/
reorder/rename); a disconnected extension (send_control raises) must never affect the route's own
response, and a FAILED op must not fire the control at all."""
from fastapi.testclient import TestClient
import pytest

from yt_playlist.web.app import create_app
from yt_playlist.controllers.youtube.playlist_deletion import run_playlist_delete
from tests.conftest import FakeClient, _track
from tests.home_fixture_support import without_metadata_providers
from tests.store_fixture_support import _file_consumer_store, bounded_consumer_schema
from tests.web_support import make_client


class _StubBridge:
    """Captures every send_control payload; can be told to raise, like a disconnected extension."""
    def __init__(self, raises=False):
        self.raises = raises
        self.calls = []

    def send_control(self, payload):
        if self.raises:
            raise RuntimeError("no extension connected")
        self.calls.append(payload)


def _client(store, provider, bridge):
    return make_client(store, provider, bridge=bridge)


def _seed_three(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Mix", 3, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track(f"v{i}", f"S{i}", "X", "Alb", 200, 1) for i in range(3)])
    fc = FakeClient(tracks={"PL1": [{"videoId": f"v{i}", "setVideoId": f"sv{i}"} for i in range(3)]})
    return iid, a, fc


def test_remove_track_posts_one_refresh_view_with_ytm_id(store):
    iid, a, fc = _seed_three(store)
    bridge = _StubBridge()
    c = _client(store, lambda: {iid: fc}, bridge)

    r = c.post(f"/playlist/{a}/remove-track", data={"video_id": "v1"})

    assert r.status_code == 200 and r.text == ""
    assert bridge.calls == [{"type": "refresh-view", "playlist": "PL1"}]


def test_disconnected_extension_does_not_break_the_route(store):
    # send_control raises when no extension is connected; the route's normal success response must
    # be returned unaffected.
    iid, a, fc = _seed_three(store)
    bridge = _StubBridge(raises=True)
    c = _client(store, lambda: {iid: fc}, bridge)

    r = c.post(f"/playlist/{a}/remove-track", data={"video_id": "v1"})

    assert r.status_code == 200 and r.text == ""
    assert [t["video_id"] for t in store.charts.playlist_tracks_detail(a)] == ["v0", "v2"]


def test_failed_op_does_not_fire_refresh_view(store):
    # A nonexistent playlist -> the op raises ValueError -> a toast, no mutation, and no control frame.
    store.accounts.upsert_account("main", None, True)
    bridge = _StubBridge()
    c = _client(store, lambda: {}, bridge)

    r = c.post("/playlist/999999/remove-track", data={"video_id": "v1"})

    assert r.status_code == 422
    assert bridge.calls == []


@pytest.mark.parametrize('song_menu', [False, True], ids=['playlist', 'song-menu'])
@pytest.mark.parametrize('disconnected', [False, True], ids=['connected', 'disconnected'])
def test_add_tracks_posts_refresh_view(store, song_menu, disconnected, caplog):
    import json
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "My Mix", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "Song A", "Artist X", "Alb", 200, 1)])
    bridge = _StubBridge(raises=disconnected)
    c = _client(store, lambda: {iid: FakeClient()}, bridge)

    with caplog.at_level('DEBUG', logger='yt_playlist.web'):
        if song_menu:
            r = c.post('/songs/add-to-playlist', json={'playlist_id': a, 'song': {
                'video_id': 'v1', 'title': 'Song A (Live)', 'artist': 'Artist X', 'duration': 250}})
            assert r.json()['message'] == 'Song added.'
        else:
            track = json.dumps({"videoId": "v1", "title": "Song A (Live)", "artist": "Artist X", "duration": 250})
            r = c.post(f"/playlist/{a}/add-tracks", data={"track": track})
            assert r.headers.get("hx-refresh") == "true"

    assert r.status_code == 200
    assert [t['video_id'] for t in store.charts.playlist_tracks_detail(a)] == ['v0', 'v1']
    assert bridge.calls == ([] if disconnected else [{"type": "refresh-view", "playlist": "PL1"}])
    if disconnected:
        assert 'refresh-view control not sent for PL1' in caplog.text


def test_rename_posts_refresh_view(store):
    iid = store.accounts.upsert_account("main", None, True)
    a = store.playlists.upsert_playlist(iid, "PL1", "Old Name", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(a, [store.tracks.upsert_track("v0", "S", "X", "Al", 200, 1)])
    bridge = _StubBridge()
    c = _client(store, lambda: {iid: FakeClient()}, bridge)

    r = c.post(f"/playlist/{a}/rename", data={"title": "New Name"})

    assert r.status_code == 200
    assert bridge.calls == [{"type": "refresh-view", "playlist": "PL1"}]


def test_reorder_posts_refresh_view(store):
    iid, a, fc = _seed_three(store)
    bridge = _StubBridge()
    c = _client(store, lambda: {iid: fc}, bridge)

    r = c.post(f"/playlist/{a}/reorder", data={"video_id": "v2", "before_video_id": "v0"})

    assert r.status_code == 204
    assert bridge.calls == [{"type": "refresh-view", "playlist": "PL1"}]


@pytest.mark.parametrize('disconnected', [False, True], ids=['connected', 'disconnected'])
def test_delete_posts_refresh_view_for_removed_playlist(store, monkeypatch, tmp_path, disconnected, caplog):
    # A YTM tab sitting on the deleted playlist should show it's gone, not a stale tracklist. The
    # local row is removed by the delete, so the control must carry the YTM id captured beforehand.
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid, a, fc = _seed_three(store)
    bridge = _StubBridge(raises=disconnected)
    c = _client(store, lambda: {iid: fc}, bridge)

    with caplog.at_level('DEBUG', logger='yt_playlist.web'):
        r = c.post("/playlists/delete", data={"ids": str(a)})

    assert r.status_code == 200 and r.headers.get('hx-refresh') == 'true'
    assert store.playlists.get_playlist(a) is not None
    assert store.playlists.get_playlist(a).playlist_scope_id in store.playlists.get_hidden_playlists()
    assert fc.deleted == []
    assert bridge.calls == ([] if disconnected else [{"type": "refresh-view", "playlist": "PL1"}])
    if disconnected:
        assert 'refresh-view control not sent for PL1' in caplog.text
    action, = store.actions.playlist_deletions('delete_pending')
    run_playlist_delete(store, action.id, {iid: fc}, 2.0)
    assert store.playlists.get_playlist(a) is None
    assert fc.deleted == ['PL1']


def test_delete_of_system_playlist_hides_only_and_does_not_fire(store, monkeypatch, tmp_path):
    # Undeletable system playlists are only hidden locally: nothing changed on YouTube, so there
    # is nothing to refresh.
    monkeypatch.setenv("YT_PLAYLIST_HOME", str(tmp_path))
    iid = store.accounts.upsert_account("main", None, True)
    lm = store.playlists.upsert_playlist(iid, "LM", "Liked Music", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(lm, [store.tracks.upsert_track("v1", "S", "X", "Al", 200, 1)])
    bridge = _StubBridge()
    c = _client(store, lambda: {iid: FakeClient()}, bridge)

    r = c.post("/playlists/delete", data={"ids": str(lm)})

    assert r.headers.get("hx-refresh") == 'true'
    assert bridge.calls == []


def _two_identity_move(store):
    i1 = store.accounts.upsert_account("main", None, True)
    i2 = store.accounts.upsert_account("Alt", None, False)
    pid = store.playlists.upsert_playlist(i1, "PL1", "Mix", 1, "h", 1.0)
    store.playlists.set_playlist_tracks(pid, [store.tracks.upsert_track("v1", "S", "X", None, None, 1)])
    return i1, i2, pid


@pytest.mark.parametrize('disconnected', [False, True], ids=['connected', 'disconnected'])
def test_move_that_deletes_source_posts_refresh_view(store,monkeypatch,tmp_path,disconnected,caplog):
    monkeypatch.setenv('YT_PLAYLIST_HOME',str(tmp_path))
    # A cross-identity MOVE deletes the source playlist on YouTube; a tab sitting on it should
    # reload to show that. The copy destination is brand new, so no refresh fires for it.
    i1, i2, pid = _two_identity_move(store)
    bridge = _StubBridge(raises=disconnected)
    source = FakeClient(tracks={"PL1": [_track("v1", "S", "X")]})
    target = FakeClient(catalog={"v1": _track("v1", "S", "X")})
    c = _client(store, lambda: {i1: source, i2: target}, bridge)

    with caplog.at_level('DEBUG', logger='yt_playlist.web'):
        r = c.post("/move/bulk", data={"ids": str(pid), "source_identity": i1, "target_identity": i2})

    assert r.status_code == 200 and "Moved" in r.text
    assert store.playlists.get_playlist(pid) is None
    assert bridge.calls == ([] if disconnected else [{"type": "refresh-view", "playlist": "PL1"}])
    if disconnected:
        assert 'refresh-view control not sent for PL1' in caplog.text


@pytest.fixture
def copy_move_library(tmp_path, native_sql_calls):
    with bounded_consumer_schema(()) as schema:
        with _file_consumer_store(tmp_path, schema) as store:
            yield store


@pytest.fixture
def copy_move_routes(monkeypatch, without_metadata_providers):
    from fastapi import APIRouter
    from yt_playlist.library import undo_capture
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, move

    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [
        module.build(ctx) for module in (app_update, audio_vibes, move)])
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())
    capture, pauses = undo_capture.capture_post, []
    # Keep real constrained readback and every retry. Provider pacing is below
    # the refresh-control assertion; test_undo_capture owns its readback rules.
    monkeypatch.setattr(undo_capture, 'capture_post', lambda *args, **kwargs:
                        capture(*args, **kwargs, sleep=pauses.append))
    return pauses


def test_copy_only_move_does_not_fire_refresh_view(copy_move_library, copy_move_routes):
    # copy_only leaves the source untouched on YouTube: nothing a tab could be viewing changed.
    store = copy_move_library
    i1, i2, pid = _two_identity_move(store)
    bridge = _StubBridge()
    c = TestClient(create_app(store, lambda: {i1: FakeClient(), i2: FakeClient()},
                              now_fn=lambda: 1.0, bridge=bridge, background_work=False),
                   base_url='http://127.0.0.1')

    with c:
        r = c.post("/move/bulk", data={"ids": str(pid), "source_identity": i1, "target_identity": i2, "copy_only": "1"})

    assert r.status_code == 200 and "Copied" in r.text
    assert bridge.calls == []
    assert copy_move_routes == [.5, 1.]
