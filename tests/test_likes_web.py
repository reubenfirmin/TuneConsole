import json
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from fastapi.testclient import TestClient
from yt_playlist.web.app import create_app
from tests.conftest import FakeClient
from tests.test_rating_capture import eventually
from tests.web_support import _client


@pytest.fixture
def live_client():
    with ExitStack() as stack:
        yield lambda app: stack.enter_context(TestClient(app, base_url='http://127.0.0.1'))




def test_track_like_toggles_liked_music(store, live_client):
    iid = store.accounts.upsert_account("main", None, True)        # the master account
    store.playlists.upsert_playlist(iid, "LM", "Liked Music", 0, "h", 1.0)   # so local `liked` can reflect it
    pl = store.playlists.upsert_playlist(iid, "PL1", "Mix", 1, "h", 1.0)
    t = store.tracks.upsert_track("v1", "Song", "X", None, None, 1)
    store.playlists.set_playlist_tracks(pl, [t])
    client = FakeClient()
    c = live_client(create_app(store, lambda: {iid: client}, now_fn=lambda: 1, background_work=False))

    recording = store.tracks.recording_for_source("v1")
    # like -> filled heart, rate_song LIKE, song added to the local LM playlist
    r = c.post(f"/track/recording/{recording}/rating", data={"status": "LIKE"})
    assert r.status_code == 200 and r.json() == {'ok': True, 'recording_id': recording, 'status': 'LIKE'}
    assert store.charts.playlist_tracks_detail(pl)[0]['liked'] is True
    eventually(lambda: client.rated == [("v1", "LIKE")])
    lm_id = next(p.id for p in store.playlists.get_playlists() if p.provider_playlist_id == "LM")
    assert len(store.playlists.get_playlist_tracks_with_meta(lm_id)) == 1   # song added to local LM

    # unlike -> outline heart, rate_song INDIFFERENT, removed from local LM
    r = c.post(f"/track/recording/{recording}/rating", data={"status": "INDIFFERENT"})
    assert r.status_code == 200 and r.json() == {'ok': True, 'recording_id': recording, 'status': 'INDIFFERENT'}
    assert store.charts.playlist_tracks_detail(pl)[0]['liked'] is False
    eventually(lambda: client.rated[-1] == ("v1", "INDIFFERENT"))
    assert len(store.playlists.get_playlist_tracks_with_meta(lm_id)) == 0   # removed from local LM


def test_liked_music_playlist_uses_header_heart_not_per_row(store):
    iid = store.accounts.upsert_account("main", None, True)
    lm = store.playlists.upsert_playlist(iid, "LM", "Liked Music", 1, "h", 1.0)
    t = store.tracks.upsert_track("v1", "Song", "X", None, None, 1)
    store.playlists.set_playlist_tracks(lm, [t])
    c = _client(store, lambda: {iid: FakeClient()})
    body = c.get(f"/playlist/{lm}").text
    assert "track-table is-lm" in body                      # per-row hearts hidden on the LM playlist
    assert "lm-heart" in body and "Liked Music" in body     # a single heart in the header instead


def test_merge_with_liked_only_offers_keep_liked_or_all(store):
    iid = store.accounts.upsert_account("main", None, True)
    lm = store.playlists.upsert_playlist(iid, "LM", "Liked Music", 1, "h", 1.0)
    pl = store.playlists.upsert_playlist(iid, "PLA", "Road Trip", 1, "h", 1.0)
    t = store.tracks.upsert_track("v1", "Song", "X", None, None, 1)
    store.playlists.set_playlist_tracks(lm, [t]); store.playlists.set_playlist_tracks(pl, [t])
    c = _client(store, lambda: {iid: FakeClient()})
    body = c.get(f"/merge?ids={lm},{pl}").text
    assert "(Road Trip), delete" not in body              # a non-Liked keeper would delete Liked -> hidden
    assert f'value="{lm}" checked' in body                # Liked is the default keeper
    assert 'value="all"' in body and "can’t be deleted" in body   # "all" still offered + the hint
    # the keep field rejects a non-Liked keeper even if posted directly
    from tests.web_support import complete_merge_update
    complete_merge_update(c, f"/merge/update?ids={lm},{pl}", data={"field": "keep", "value": str(pl)})
    assert f'value="{lm}" checked' in c.get(f"/merge?ids={lm},{pl}").text   # unchanged: still Liked


def test_add_tracks_to_liked_music_likes_each_song(store, live_client):
    """Adding an alternate version (or 'complete this playlist' pick) while viewing Liked Music must
    *like* the song. YouTube rejects directly-added tracks on the system-managed LM playlist, so the
    add is shimmed into a like, which is the only thing that actually lands a song in Liked Music."""
    iid = store.accounts.upsert_account("main", None, True)
    lm = store.playlists.upsert_playlist(iid, "LM", "Liked Music", 0, "h", 1.0)
    client = FakeClient()
    c = live_client(create_app(store, lambda: {iid: client}, now_fn=lambda: 1, background_work=False))
    # a brand-new alternate version not yet in the local catalog
    alt = {"videoId": "v9", "title": "Alt Take", "artist": "X", "album": "Album",
           "album_browse": "MPRE-release", "artist_browse_id": "UC-artist",
           "artists": [{"name": "X", "id": "UC-artist"},
                       {"name": "Guest", "id": "UC-guest"}],
           "video_type": "MUSIC_VIDEO_TYPE_ATV", "thumbnail": ""}

    r = c.post(f"/playlist/{lm}/add-tracks", data={"track": json.dumps(alt)})

    assert r.status_code == 200                                    # success refresh, not the error toast
    assert client.rated == [("v9", "LIKE")]                        # liked on YouTube, not a doomed add
    eventually(lambda: bool(store.playlists.get_playlist_tracks_with_meta(lm)))
    lm_meta = store.playlists.get_playlist_tracks_with_meta(lm)
    assert [m[1] for m in lm_meta] == ["v9"]                       # now shows in Liked Music locally
    source = store.conn.execute(
        "SELECT artist_browse_id,album_browse_id,video_type FROM track_sources WHERE video_id=?",
        ("v9",)).fetchone()
    assert tuple(source) == ("UC-artist", "MPRE-release", "MUSIC_VIDEO_TYPE_ATV")
    entry = store.tracks.track_ids_for_videos(["v9"])["v9"]
    assert [(credit['credit'], credit['browse_ids']) for credit in store.artists.track_credits(entry)] == [
        ("X", ["UC-artist"]), ("Guest", ["UC-guest"])]
    assert store.conn.execute(
        "SELECT available FROM track_sources WHERE video_id=?", ("v9",)).fetchone()[0] is None


def test_unknown_track_like_without_main_account_does_not_use_another_account(store):
    iid = store.accounts.upsert_account("alt", None, False)       # no main configured
    other_account = FakeClient()
    c = _client(store, lambda: {iid: other_account})
    r = c.post("/now-playing/rate", json={"action": "like", "videoId": "v1", "likeStatus": "LIKE"})
    assert r.status_code == 200 and r.json() == {'ok': False}
    assert other_account.rated == []
    assert store.playback_feedback.pending() == 0


@pytest.mark.parametrize("status", ["LIKE", "DISLIKE", "INDIFFERENT"])
@pytest.mark.parametrize("synced_likes", [False, True])
def test_saved_rating_drives_both_hearts_and_survives_stale_player(store, status, synced_likes, live_client):
    from yt_playlist.library import live_plays
    from tests import player_event_support as player_events

    iid = store.accounts.upsert_account("main", None, True)
    if synced_likes:
        store.playlists.upsert_playlist(iid, "LM", "Liked Music", 0, "h", 1)
    pl = store.playlists.upsert_playlist(iid, "Mix", "Mix", 1, "h", 1)
    tid = store.tracks.upsert_track("v1", "Song", "Artist", None, 200, 1)
    store.playlists.set_playlist_tracks(pl, [tid])
    client = FakeClient()
    app = create_app(store, lambda: {iid: client}, now_fn=lambda: 1000, background_work=False)
    c = live_client(app)
    bridge = app.state.ctx.bridge
    bridge.now_playing = {"video_id": "v1", "title": "Song", "likeStatus": ""}
    payload = {"action": "dislike" if status == "DISLIKE" else "like",
               "videoId": "v1", "likeStatus": status}
    assert c.post("/now-playing/rate", json=payload).json() == {'ok': True, 'recording_id': 1, 'status': status}
    eventually(lambda: client.rated == [("v1", status)])
    assert c.get("/bridge/status").json()["now_playing"]["likeStatus"] == status
    assert store.charts.playlist_tracks_detail(pl)[0]["liked"] is (status == "LIKE")

    # A stale native LIKE after an API unlike/dislike cannot restore the old rating or model.
    ctx = SimpleNamespace(store=store)
    live_plays.handle_play_event(ctx, {"title": "Song", "artist": "Artist", "videoId": "v1",
                                     "likeStatus": "LIKE", "brandId": ""}, 1001)
    assert store.tracks.item_rating(iid, "v1")["status"] == status
    key = store.tracks.identity_key_for_video("v1")
    assert (key in store.rec_model.recent_liked_keys()) is (status == "LIKE")
    assert (key in store.rec_model.disliked_identity_keys()) is (status == "DISLIKE")

    # A subsequent confirmed action made in YouTube Music remains authoritative.
    player_events.handle_player_event(ctx, {
        "kind": "rate", "url": "https://music.youtube.com/youtubei/v1/like/removelike",
        "brandKnown": True,
        "body": json.dumps({"target": {"videoId": "v1"}}), "brandId": "",
        "phase": "settled", "success": True, "httpStatus": 200}, 1002)
    eventually(lambda: store.tracks.item_rating(iid, 'v1')['status'] == 'INDIFFERENT')
    assert c.get("/bridge/status").json()["now_playing"]["likeStatus"] == "INDIFFERENT"
    assert store.charts.playlist_tracks_detail(pl)[0]["liked"] is False
    assert key not in store.rec_model.recent_liked_keys()
    assert key not in store.rec_model.disliked_identity_keys()


def test_now_playing_rating_waits_for_its_account_without_falling_back(store, live_client):
    main = store.accounts.upsert_account("main", None, True)
    other = store.accounts.upsert_account("other", "brand", False)
    remote = FakeClient()
    clients = {other: remote}
    c = live_client(create_app(store, lambda: clients, now_fn=lambda: 1, background_work=False))
    result = c.post("/now-playing/rate", json={"action": "like", "videoId": "v1", "likeStatus": "LIKE"})
    assert result.json() == {'ok': True, 'recording_id': None, 'status': 'LIKE'}
    assert remote.rated == []
    assert store.tracks.item_rating(main, "v1")['status'] == 'LIKE'
    main_client = FakeClient()
    clients[main] = main_client
    c.app.state.ctx._schedule_journal('rating delivery', c.app.state.ctx._deliver_ratings)
    eventually(lambda: main_client.rated == [('v1', 'LIKE')])
    assert remote.rated == []


def test_failed_provider_delivery_preserves_the_saved_clear_and_retries(store, monkeypatch, live_client):
    from yt_playlist.library import ratings

    iid = store.accounts.upsert_account("main", None, True)
    store.playlists.upsert_playlist(iid, "LM", "Liked Music", 0, "h", 1)
    store.tracks.upsert_track("v1", "Song", "Artist", None, 200, 1)
    client = FakeClient()
    c = live_client(create_app(store, lambda: {iid: client}, now_fn=lambda: 1, background_work=False))
    recording = store.tracks.recording_for_source("v1")
    assert c.post(f"/track/recording/{recording}/rating", data={"status": "LIKE"}).status_code == 200
    eventually(lambda: client.rated == [('v1', 'LIKE')])
    attempts = []
    original = client.rate_song
    monkeypatch.setattr(client, "rate_song", lambda *args: attempts.append(args) or {"status": "STATUS_FAILED"})
    monkeypatch.setattr(ratings, "with_retry", lambda fn: fn())
    response = c.post("/now-playing/rate", json={"action": "like", "videoId": "v1", "likeStatus": "INDIFFERENT"})
    assert response.json() == {'ok': True, 'recording_id': 1, 'status': 'INDIFFERENT'}
    eventually(lambda: bool(attempts))
    assert store.tracks.item_rating(iid, "v1")['status'] == 'INDIFFERENT'
    lm = next(p for p in store.playlists.get_playlists() if p.provider_playlist_id == "LM")
    assert store.playlists.get_playlist_tracks_with_meta(lm.id) == []
    assert store.playback_feedback.pending() == 1
    monkeypatch.setattr(client, 'rate_song', original)
    c.app.state.ctx._schedule_journal('rating delivery', c.app.state.ctx._deliver_ratings)
    eventually(lambda: client.rated[-1] == ('v1', 'INDIFFERENT'))
    eventually(lambda: store.playback_feedback.pending() == 0)
