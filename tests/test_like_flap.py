# The like-ratchet fix: YTM's likeStatus is per-context, so a liked track that also sits in
# ordinary playlists reads INDIFFERENT there. These tests pin the three guards that stop the
# resulting flap from corrupting the taste model:
#   1. sync's rated map is priority-ordered (LIKE beats INDIFFERENT; only DISLIKE beats LIKE)
#   2. player-pipeline INDIFFERENT never clears (the sync's whole-run INDIFFERENT owns un-like)
#   3. rating flaps and same-day re-likes do not add independent learning support
import json

import pytest

from yt_playlist.library import live_plays
from tests import player_event_support as player_events
from tests import sync_support as sync
from yt_playlist.controllers import library_synchronization as acquisition
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE
from yt_playlist.rec import permanent_taste, transient
from yt_playlist.util import genre_map
from yt_playlist.util.matching import identity_key
from tests.conftest import FakeClient
from tests.retained_rating_support import apply_model_ratings, observe_rating


def _t(status):
    return {"videoId": "v1", "title": "Song", "artists": [{"name": "Band"}],
            "album": {"name": "X"}, "duration_seconds": 200, "likeStatus": status}


def _client(order):
    """One library where the same track reads LIKE in playlist A and INDIFFERENT in playlist B;
    `order` controls which playlist the sync fetches first (the old map was last-writer-wins)."""
    pls = [{"playlistId": "A", "title": "Liked-ish", "count": 1},
           {"playlistId": "B", "title": "Ordinary", "count": 1}]
    if order == "indifferent_last":
        pls = pls
    else:
        pls = list(reversed(pls))
    return FakeClient(playlists=pls, tracks={"A": [_t("LIKE")], "B": [_t("INDIFFERENT")]})


KEY = identity_key("Song", "Band")


def test_flap_like_wins_within_a_run_both_orders(store):
    iid = store.accounts.upsert_account("main", None, True)
    for order in ("indifferent_last", "like_last"):
        sync.sync_identity(store, iid, _client(order), now=1000.0)
        assert KEY in store.rec_model.recent_liked_keys(), order          # the like held
        assert store.rec_model.like_provenance(KEY) == "sync", order


def test_flap_keeps_one_synced_like_across_three_runs(store):
    iid = store.accounts.upsert_account("main", None, True)
    for i, order in enumerate(("indifferent_last", "like_last", "indifferent_last")):
        sync.sync_identity(store, iid, _client(order), now=1000.0 + i)
        assert store.rec_model.recent_liked_keys() == [KEY]
        assert store.rec_model.like_provenance(KEY) == 'sync'
        assert store.rec_model.recent_liked_with_ts() == []
    rows = store.rec_model.repository.rating_rows([KEY])
    assert [(row['kind'], row['created_at']) for row in rows] == [('like', 1000.)]
    assert not permanent_taste.prepare(store, 1002.)
    assert store.rec_proposals.get_proposals(PERMANENT_SURFACE)['facets'] == {}


def test_whole_run_indifferent_still_clears(store):
    iid = store.accounts.upsert_account("main", None, True)
    sync.sync_identity(store, iid, _client("indifferent_last"), now=1000.0)
    assert KEY in store.rec_model.recent_liked_keys()
    # a genuine un-like: EVERY context now reads INDIFFERENT
    gone = FakeClient(playlists=[{"playlistId": "A", "title": "Liked-ish", "count": 1},
                                 {"playlistId": "B", "title": "Ordinary", "count": 1}],
                      tracks={"A": [_t("INDIFFERENT")], "B": [_t("INDIFFERENT")]})
    sync.sync_identity(store, iid, gone, now=2000.0)
    assert KEY not in store.rec_model.recent_liked_keys()


def test_dislike_still_beats_like_within_a_run(store):
    iid = store.accounts.upsert_account("main", None, True)
    fake = FakeClient(playlists=[{"playlistId": "A", "title": "a", "count": 1},
                                 {"playlistId": "B", "title": "b", "count": 1}],
                      tracks={"A": [_t("DISLIKE")], "B": [_t("LIKE")]})
    sync.sync_identity(store, iid, fake, now=1000.0)
    assert KEY in store.rec_model.disliked_identity_keys()
    assert KEY not in store.rec_model.recent_liked_keys()


def _item_rating(store, iid):
    rating = store.tracks.item_rating(iid, 'v1')
    return rating['status'], rating['observed_at']


@pytest.mark.parametrize("status", ["LIKE", "DISLIKE"])
@pytest.mark.parametrize("order", ["indifferent_last", "like_last"])
def test_missing_rating_context_preserves_feedback_until_complete_sync(store, monkeypatch, status, order):
    iid = store.accounts.upsert_account("main", None, True)
    client = _client(order)
    client._tracks["A"] = [_t(status)]
    sync.sync_identity(store, iid, client, now=1000.0)
    cached = next(p for p in store.playlists.get_playlists() if p.provider_playlist_id == "A")
    cached_tracks = store.playlists.get_playlist_tracks_with_meta(cached.id)
    fetch = client.get_playlist

    def unavailable(pid, limit=None):
        if pid == "A":
            raise RuntimeError("liked context unavailable")
        return fetch(pid, limit=limit)

    monkeypatch.setattr(acquisition, "with_retry", lambda fn, **kw: fn())
    monkeypatch.setattr(client, "get_playlist", unavailable)
    sync.sync_identity(store, iid, client, now=2000.0)
    assert _item_rating(store, iid) == (status, 1000.0)
    assert (KEY in store.rec_model.recent_liked_keys()) == (status == "LIKE")
    assert (KEY in store.rec_model.disliked_identity_keys()) == (status == "DISLIKE")
    assert store.playlists.get_playlist_tracks_with_meta(cached.id) == cached_tracks

    # A later successful read restores authority, without re-graduating the rating.
    theme = store.rec_signals.get_theme("artist:Band")
    monkeypatch.setattr(client, "get_playlist", fetch)
    sync.sync_identity(store, iid, client, now=3000.0)
    assert _item_rating(store, iid) == (status, 3000.0)
    assert store.rec_signals.get_theme("artist:Band") == theme
    client._tracks["A"] = [_t("INDIFFERENT")]
    sync.sync_identity(store, iid, client, now=4000.0)
    assert _item_rating(store, iid) == ("INDIFFERENT", 4000.0)
    assert KEY not in store.rec_model.recent_liked_keys()
    assert KEY not in store.rec_model.disliked_identity_keys()


@pytest.mark.parametrize("status", ["LIKE", "DISLIKE"])
def test_partial_sync_still_accepts_explicit_ratings(store, monkeypatch, status):
    iid = store.accounts.upsert_account("main", None, True)
    client = _client("indifferent_last")
    monkeypatch.setattr(acquisition, "with_retry", lambda fn, **kw: fn())

    def partial(pid, limit=None):
        if pid == "A":
            raise RuntimeError("other context unavailable")
        return {"tracks": [_t(status)]}

    monkeypatch.setattr(client, "get_playlist", partial)
    sync.sync_identity(store, iid, client, now=1000.0)
    assert _item_rating(store, iid) == (status, 1000.0)
    assert (KEY in store.rec_model.recent_liked_keys()) == (status == "LIKE")
    assert (KEY in store.rec_model.disliked_identity_keys()) == (status == "DISLIKE")


@pytest.mark.parametrize("detail", [
    {"tracks": [], "trackCount": 1},
    {"tracks": [], "continuation": "next-page"},
    {"tracks": [_t(None)]},
    {},
    {"error": "unavailable", "tracks": []},
    {"status": "STATUS_FAILED", "tracks": []},
])
def test_incomplete_rating_context_is_unknown(store, monkeypatch, detail):
    iid = store.accounts.upsert_account("main", None, True)
    client = _client("indifferent_last")
    sync.sync_identity(store, iid, client, now=1000.0)
    fetch = client.get_playlist
    monkeypatch.setattr(client, "get_playlist",
                        lambda pid, limit=None: detail if pid == "A" else fetch(pid, limit=limit))
    sync.sync_identity(store, iid, client, now=2000.0)
    assert _item_rating(store, iid) == ("LIKE", 1000.0)
    assert KEY in store.rec_model.recent_liked_keys()


@pytest.mark.parametrize("pages", [
    {"continuation": "unread-page"},
    {"continuations": [{"nextContinuationData": {"continuation": "unread-page"}}]},
])
@pytest.mark.parametrize("status", ["LIKE", "DISLIKE"])
def test_unread_pages_preserve_ratings_until_complete_recovery(store, monkeypatch, pages, status):
    iid = store.accounts.upsert_account("main", None, True)
    client = _client("indifferent_last")
    client._tracks["A"] = [_t(status)]
    sync.sync_identity(store, iid, client, now=1000.0)
    fetch = client.get_playlist

    # No trackCount is supplied: pagination alone must prevent a neutral first page
    # from disproving the rating on the unread page.
    monkeypatch.setattr(client, "get_playlist", lambda pid, limit=None:
                        {"tracks": [_t("INDIFFERENT")], **pages} if pid == "A"
                        else fetch(pid, limit=limit))
    result = sync.sync_identity(store, iid, client, now=2000.0)
    assert result["resources"]["playlists"]["status"] == "partial"
    assert _item_rating(store, iid) == (status, 1000.0)
    assert (KEY in store.rec_model.recent_liked_keys()) == (status == "LIKE")
    assert (KEY in store.rec_model.disliked_identity_keys()) == (status == "DISLIKE")

    theme = store.rec_signals.get_theme("artist:Band")
    monkeypatch.setattr(client, "get_playlist", fetch)
    sync.sync_identity(store, iid, client, now=3000.0)
    assert _item_rating(store, iid) == (status, 3000.0)
    assert store.rec_signals.get_theme("artist:Band") == theme
    client._tracks["A"] = [_t("INDIFFERENT")]
    sync.sync_identity(store, iid, client, now=4000.0)
    assert _item_rating(store, iid) == ("INDIFFERENT", 4000.0)
    assert KEY not in store.rec_model.recent_liked_keys()
    assert KEY not in store.rec_model.disliked_identity_keys()


def _ctx(s):
    return type("C", (), {"store": s})()


def _play_msg(**over):
    m = {"type": "play", "title": "Song", "artist": "Band", "thumbnail": "",
         "likeStatus": "INDIFFERENT", "videoId": "v1", "playlist": "", "brandId": ""}
    m.update(over)
    return m


def test_pevent_indifferent_never_clears_a_like(store):
    from yt_playlist.composition import playback_feedback

    store.accounts.upsert_account("main", None, True)
    live_plays.handle_play_event(_ctx(store), _play_msg(likeStatus='LIKE'), 900.0)
    # the player readout shows INDIFFERENT before YTM hydrates the real rating
    live_plays.handle_play_event(_ctx(store), _play_msg(likeStatus="INDIFFERENT"), 1000.0)
    playback_feedback.drain(store)
    assert KEY in store.rec_model.recent_liked_keys()


def test_pevent_like_records_sync_provenance(store):
    from yt_playlist.composition import playback_feedback

    store.accounts.upsert_account("main", None, True)
    live_plays.handle_play_event(_ctx(store), _play_msg(likeStatus="LIKE"), 1000.0)
    playback_feedback.drain(store)
    assert store.rec_model.like_provenance(KEY) == "sync"
    assert store.rec_model.recent_liked_with_ts() == []


def test_rate_removelike_pevent_does_not_clear_a_like(store):
    from yt_playlist.composition import playback_feedback

    store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("v1", "Song", "Band", "", None)
    live_plays.handle_play_event(_ctx(store), _play_msg(likeStatus='LIKE'), 900.0)
    body = json.dumps({"target": {"videoId": "v1"}})
    msg = {"kind": "rate", "url": ".../youtubei/v1/like/removelike", "body": body, "brandId": "", "brandKnown": True}
    assert player_events.handle_player_event(_ctx(store), msg, 1000.0) is True   # persisted raw
    playback_feedback.drain(store)
    assert KEY in store.rec_model.recent_liked_keys()                    # but the like is untouched


def test_rate_like_pevent_acts_with_action_provenance(store):
    from yt_playlist.composition import playback_feedback

    store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("v1", "Song", "Band", "", None)
    body = json.dumps({"target": {"videoId": "v1"}})
    msg = {"kind": "rate", "url": ".../youtubei/v1/like/like", "body": body, "brandId": "", "brandKnown": True}
    msg.update(phase="settled", success=True, httpStatus=200)
    player_events.handle_player_event(_ctx(store), msg, 1000.0)
    playback_feedback.drain(store)
    assert store.rec_model.like_provenance(KEY) == "action"


def _genre_track(store):
    tid = store.tracks.upsert_track("v1", "Song", "Band", None, None)
    store.tracks.set_track_genre(tid, "Techno")
    fam = genre_map.family("Techno")
    return f"genre:{fam}"


def test_like_clear_rerecord_keeps_one_day_of_deliberate_support(store):
    axis = _genre_track(store)
    observe_rating(store, KEY, 'LIKE', 1000., provenance='api')
    assert store.rec_model.recent_liked_with_ts() == [(KEY, 1000.)]
    assert transient.facet_leans(store, 1000.)[axis] > 0
    assert not permanent_taste.prepare(store, 1000.)
    original = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    assert original['facets'][axis]['deliberate_days'] == 1
    assert axis not in original['weights']

    observe_rating(store, KEY, 'INDIFFERENT', 2000., provenance='api')
    assert store.rec_model.recent_liked_with_ts() == []
    assert axis not in transient.facet_leans(store, 2000.)
    observe_rating(store, KEY, 'LIKE', 3000., provenance='api')
    assert store.rec_model.recent_liked_with_ts() == [(KEY, 3000.)]
    assert transient.facet_leans(store, 3000.)[axis] > 0
    assert not permanent_taste.prepare(store, 3000.)
    replayed = store.rec_proposals.get_proposals(PERMANENT_SURFACE)
    assert replayed['facets'][axis] == original['facets'][axis]
    assert axis not in replayed['weights']


def test_dislike_clear_rerecord_does_not_regraduate(store):
    axis = _genre_track(store)
    apply_model_ratings(store, {KEY: "DISLIKE"}, 1000.0)
    assert store.rec_signals.get_theme(axis) is None
    # a like supersedes (clears the dislike row), then the user dislikes again
    apply_model_ratings(store, {KEY: "LIKE"}, 2000.0)
    assert KEY not in store.rec_model.disliked_identity_keys()
    theme_after_like = store.rec_signals.get_theme(axis)
    apply_model_ratings(store, {KEY: "DISLIKE"}, 3000.0)
    assert KEY in store.rec_model.disliked_identity_keys()                       # suppression is back
    assert store.rec_signals.get_theme(axis) == theme_after_like                   # no second negative feed
