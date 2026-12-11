"""DAO suite for TrackRepo (track rows + genre/year enrichment)."""
from yt_playlist.util.matching import identity_key


def test_upsert_dedupes_by_identity_and_backfills(store):
    a = store.tracks.upsert_track("v1", "Song", "Artist", "Album", 100)
    b = store.tracks.upsert_track("v1", "Song", "Artist", "Album", 100, thumbnail="t.jpg")
    assert a == b                                          # same identity_key + video_id → same row
    assert store.conn.execute("SELECT thumbnail FROM catalog_tracks WHERE id=?", (a,)).fetchone()["thumbnail"] == "t.jpg"


def test_manual_genre_year_overrides(store):
    t = store.tracks.upsert_track("v1", "S", "A", "Al", 100)
    store.tracks.set_track_genre(t, "Techno")
    store.tracks.set_track_year(t, "1999")
    assert store.tracks.get_track_enrichment(t) == ("Techno", "1999")
    store.tracks.set_track_genre(t, "")                    # blank clears
    assert store.tracks.get_track_enrichment(t) == ("", "1999")
    store.tracks.set_track_year(t, "2020")
    assert store.tracks.get_track_enrichment(t) == ("", "2020")


def test_set_title_artist_and_reset(store):
    t = store.tracks.upsert_track("v1", "Bad - Title (junk)", "Bad Artist", "Al", 100)
    store.tracks.set_track_title(t, "Good Title")
    store.tracks.set_track_artist(t, "Good Artist")
    row = store.conn.execute("SELECT title, artist FROM catalog_tracks WHERE id=?", (t,)).fetchone()
    assert (row["title"], row["artist"]) == ("Good Title", "Good Artist")
    store.tracks.reset_track_title(t)
    store.tracks.reset_track_artist(t)
    row = store.conn.execute("SELECT title, artist FROM catalog_tracks WHERE id=?", (t,)).fetchone()
    assert (row["title"], row["artist"]) == ("Bad - Title (junk)", "Bad Artist")


def test_set_title_rejects_blank(store):
    t = store.tracks.upsert_track("v1", "Keep Me", "A", "Al", 100)
    store.tracks.set_track_title(t, "   ")
    assert store.conn.execute("SELECT title FROM catalog_tracks WHERE id=?", (t,)).fetchone()["title"] == "Keep Me"


def test_preferred_provider_fills_metadata_and_manual_choices_survive_refresh(store):
    t = store.tracks.upsert_track("v1", "S", "A", "Al", 100)
    providers = ('musicbrainz', 'lastfm')
    store.enrichment.apply_provider_fields(t, 'musicbrainz', {'genre': 'House', 'year': '2001'}, providers=providers)
    store.enrichment.apply_provider_fields(t, 'lastfm', {'genre': 'Trance', 'year': '2002'}, providers=providers)
    assert store.tracks.get_track_enrichment(t) == ("", "2001")
    store.tracks.set_track_genre(t, 'House')
    assert store.tracks.get_track_enrichment(t) == ("House", "2001")
    store.tracks.set_track_genre(t, '')
    store.enrichment.apply_provider_fields(t, 'musicbrainz', {'genre': 'Techno', 'year': '2003'}, providers=providers)
    assert store.tracks.get_track_enrichment(t) == ('', '2003')


def test_waterfall_selects_missing_genre_and_year_in_playlist_order(store):
    iid = store.accounts.upsert_account("me", None, True)
    p = store.playlists.upsert_playlist(iid, "P", "P", 0, "h", 0.0)
    t1 = store.tracks.upsert_track("v1", "S1", "A", "Al", 100)
    t2 = store.tracks.upsert_track("v2", "S2", "A", "Al", 100)
    store.playlists.set_playlist_tracks(p, [t1, t2])
    store.enrichment.apply_provider_fields(t1, 'musicbrainz', {'genre': 'House', 'year': '2001'})
    store.tracks.set_track_genre(t1, 'House')
    store.enrichment.apply_provider_fields(t1, 'deezer', {'bpm': 120, 'energy': .5, 'danceability': .5})
    store.tracks.set_track_art(t1, 'https://example.com/cover.jpg')
    assert [r["id"] for r in store.tracks.tracks_for_waterfall(p)] == [t2]


def test_track_ids_for_videos_latest_wins(store):
    t = store.tracks.upsert_track("v1", "S", "A", "Al", 100)
    assert store.tracks.track_ids_for_videos(["v1", "nope"]) == {"v1": t}


def test_identity_key_for_video(store):
    store.tracks.upsert_track("vidX", "Song", "Artist", "", None, True, None, None, None, None)
    assert store.tracks.identity_key_for_video("vidX") == identity_key("Song", "Artist")
    assert store.tracks.identity_key_for_video("nope") is None
