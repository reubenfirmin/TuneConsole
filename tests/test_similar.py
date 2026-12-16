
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


def test_songs_like_this_non_playlist_renders_bookmark_only_for_discovery_and_keeps_hover_play(store, monkeypatch):
    iid, c = _client(store)
    a = [store.tracks.upsert_track(f"a{i}", f"A{i}", "AB", None, None) for i in range(6)]
    [store.tracks.upsert_track(f"b{i}", f"B{i}", "BB", None, None) for i in range(6)]
    pl = store.playlists.upsert_playlist(iid, "P", "P", 12, "h", 0.0)
    store.playlists.set_playlist_tracks(pl, a)
    model_support.build_track_model(store, dim=4)

    seed_key = store.tracks.identity_key_for_video("a0")
    lib_key = store.tracks.identity_key_for_video("a1")
    disc_key = store.discovery.upsert_discovered_track(
        "disc song|disc artist", "disc0000001", "Disc Song", "Disc Artist",
        "Disc Album", "MPREdisc", None, None, None, 1000.0)
    monkeypatch.setattr(embed, "track_neighbors", lambda s, key, topn=12: [
        (lib_key, 0.95), (disc_key, 0.85)] if key == seed_key else [])

    no_pid = c.get("/track/a0/similar")
    assert no_pid.status_code == 200
    assert "Similar songs from your library" not in no_pid.text
    assert 'class="pl-play"' in no_pid.text
    assert 'class="alt-title"' in no_pid.text
    assert 'name="track"' not in no_pid.text
    assert no_pid.text.count('tcSongBookmark(') == 1
    assert 'disc0000001' in no_pid.text and '"a1"' not in no_pid.text.split('tcSongBookmark(')[1]

    with_pid = c.get(f"/track/a0/similar?pid={pl}")
    assert with_pid.status_code == 200
    assert "Similar songs from your library" not in with_pid.text
    assert "Choose songs to add immediately after this track." in with_pid.text
    assert 'name="track"' in with_pid.text
    assert 'Add to playlist' in with_pid.text
    assert 'tcSongBookmark(' not in with_pid.text
