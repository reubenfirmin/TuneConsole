"""Cluster seed retrieval and its search response projection.

Returns vector-backed seeds across three kinds (artist / playlist / song); each result carries the
identity_keys it contributes to a node's centroid. Only keys that have a built vector are eligible:
a seed with no vector would contribute nothing to the centroid.
"""
import numpy as np

from yt_playlist.util.matching import identity_key
from yt_playlist.web.cluster_projection import search_results


def _search(store, query, *, limit=10):
    return search_results(store.cluster_evidence.seed_matches(query, limit=limit))


def _vec(store, keys):
    rows = [(k, np.ones(4, dtype=np.float32).tobytes()) for k in keys]
    store.rec_model.replace_rec_vectors(rows)


def _seed_library(store):
    iid = store.accounts.upsert_account("main", None, True)
    # Two Ritmo tracks, one Mogwai track, all modelled; one unmodelled Ritmo track (no vector).
    r1 = store.tracks.upsert_track("r1", "Spektrum", "Ritmo", None, None)
    r2 = store.tracks.upsert_track("r2", "Pranava", "Ritmo", None, None)
    r3 = store.tracks.upsert_track("r3", "Unmodelled", "Ritmo", None, None)   # no vector -> not eligible
    m1 = store.tracks.upsert_track("m1", "Mogwai Fear Satan", "Mogwai", None, None)
    pl = store.playlists.upsert_playlist(iid, "PL1", "Late Night Drive", 2, "h", 0.0)
    store.playlists.set_playlist_tracks(pl, [r1, m1])
    _vec(store, [identity_key("Spektrum", "Ritmo"), identity_key("Pranava", "Ritmo"),
                 identity_key("Mogwai Fear Satan", "Mogwai")])
    return iid, pl


def test_artist_result_carries_all_modelled_keys(store):
    _seed_library(store)
    res = _search(store, "rit", limit=10)
    artist = next(r for r in res if r["kind"] == "artist" and r["label"] == "Ritmo")
    assert set(artist["keys"]) == {identity_key("Spektrum", "Ritmo"),
                                   identity_key("Pranava", "Ritmo")}   # the unmodelled one is dropped


def test_song_result_is_single_key(store):
    _seed_library(store)
    res = _search(store, "pranava", limit=10)
    song = next(r for r in res if r["kind"] == "song")
    assert song["keys"] == [identity_key("Pranava", "Ritmo")]
    assert song["label"] == "Pranava"


def test_playlist_result_carries_its_keys(store):
    _seed_library(store)
    res = _search(store, "late night", limit=10)
    pl = next(r for r in res if r["kind"] == "playlist")
    assert set(pl["keys"]) == {identity_key("Spektrum", "Ritmo"),
                               identity_key("Mogwai Fear Satan", "Mogwai")}


def test_matches_nothing_returns_empty(store):
    _seed_library(store)
    assert _search(store, "zzzznomatch", limit=10) == []


def test_repeated_search_sees_current_library(store):
    _seed_library(store)
    assert _search(store, "cafe") == []
    store.tracks.upsert_track("new", "Café", "Charlotte", None, None)
    _vec(store, [identity_key("Café", "Charlotte")])
    assert [song["label"] for song in _search(store, "cafe")] == ["Café"]


def test_song_ranking_prefers_exact_then_prefix(store):
    """Best match lands within the limit: an exact title beats a prefix match beats a mid-string hit,
    even when alphabetical order would bury it (an old pure-alpha ORDER BY surfaced the wrong rows)."""
    store.accounts.upsert_account("main", None, True)
    # Alphabetically: "Acid LSD" < "LSD" < "LSD Trip" < "The LSD Song". Relevance wants "LSD" first.
    titles = ["Acid LSD", "LSD", "LSD Trip", "The LSD Song"]
    for i, title in enumerate(titles):
        store.tracks.upsert_track(f"v{i}", title, "Hallucinogen", None, None)
    _vec(store, [identity_key(t, "Hallucinogen") for t in titles])
    res = [r for r in _search(store, "LSD", limit=10) if r["kind"] == "song"]
    assert res[0]["label"] == "LSD"            # exact match first, despite "Acid LSD" sorting earlier
    assert res[1]["label"] == "LSD Trip"       # then the prefix match, before the mid-string hits
    # And with a tight limit the exact match still makes the cut.
    top = [r for r in _search(store, "LSD", limit=1) if r["kind"] == "song"]
    assert top and top[0]["label"] == "LSD"


def test_search_is_punctuation_insensitive(store):
    """#48: typing 'LSD' must find a track stored as 'L.S.D.' (and 'cafe' must find 'Café'). The
    period/accent fall out of the normalized match key, so the query needn't reproduce them."""
    store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("v1", "L.S.D.", "Hallucinogen", None, None)
    store.tracks.upsert_track("v2", "Café", "Charlotte", None, None)
    _vec(store, [identity_key("L.S.D.", "Hallucinogen"), identity_key("Café", "Charlotte")])
    songs = [r for r in _search(store, "LSD", limit=10) if r["kind"] == "song"]
    assert [s["label"] for s in songs] == ["L.S.D."]
    cafe = [r for r in _search(store, "cafe", limit=10) if r["kind"] == "song"]
    assert [c["label"] for c in cafe] == ["Café"]
