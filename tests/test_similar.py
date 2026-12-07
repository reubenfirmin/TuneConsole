
from yt_playlist.rec import embed
from tests import model_support
from tests.conftest import FakeClient
from tests.web_support import account_client


def _client(store):
    client, iid, _ = account_client(store)
    return iid, client


def test_songs_like_this_renders_neighbours(store):
    iid, c = _client(store)
    A = [store.tracks.upsert_track(f"a{i}", f"A{i}", "AB", None, None) for i in range(6)]
    [store.tracks.upsert_track(f"b{i}", f"B{i}", "BB", None, None) for i in range(6)]
    store.playlists.set_playlist_tracks(store.playlists.upsert_playlist(iid, "P", "P", 12, "h", 0.0), A)
    model_support.build_track_model(store, dim=4)

    r = c.get("/track/a0/similar")              # a0's video_id
    assert r.status_code == 200
    assert "Songs like" in r.text
    assert "A1" in r.text                        # nearest neighbours rendered
    assert r.text.index("A1") < r.text.index("B0")   # A-cluster ranks above the other cluster


def test_songs_like_unknown_video_renders_empty(store):
    _, c = _client(store)
    r = c.get("/track/nope/similar")
    assert r.status_code == 200                 # graceful: no key -> "no similar tracks yet"
