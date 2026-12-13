"""Search against real catalog identities, credits, memberships and quarantine."""


def _seed(store):
    iid = store.accounts.upsert_account("main", None, True)
    # Ritmo: 3 tracks across 2 albums; Mogwai: 1 track. One track titled "Ritmo Caliente".
    r1 = store.tracks.upsert_track("r1", "Spektrum", "Ritmo", "Ritmo LP", None,
                            album_browse_id="MPREb_ritmolp", thumbnail="http://t/r1.jpg")
    r2 = store.tracks.upsert_track("r2", "Pranava", "Ritmo", "Ritmo LP", None,
                            album_browse_id="MPREb_ritmolp")
    r3 = store.tracks.upsert_track("r3", "Cumbre", "Ritmo", "Sierra", None,
                            album_browse_id="MPREb_sierra")
    m1 = store.tracks.upsert_track("m1", "Ritmo Caliente", "Mogwai", "Hardcore", None)
    pl = store.playlists.upsert_playlist(iid, "PL1", "Late Night Drive", 2, "h", 0.0)
    named = store.playlists.upsert_playlist(iid, "PL2", "Ritmo Mix", 1, "h2", 0.0)
    store.playlists.set_playlist_tracks(pl, [r1, m1])
    store.playlists.set_playlist_tracks(named, [r3])
    return iid


def test_artist_pivot_sets_primary_and_sections(store):
    _seed(store)
    res = store.search.omni_search("ritmo")
    assert res["primary_artist"]["name"] == "Ritmo"          # most tracks => primary
    kinds = [s["kind"] for s in res["sections"]]
    assert "artist" in kinds
    assert "songs" in kinds
    assert "tracks_by" not in kinds
    assert "albums_by" in kinds
    assert "playlists_featuring" in kinds


def _section(result, kind):
    return next((s["rows"] for s in result["sections"] if s["kind"] == kind), [])


def test_identical_versions_share_a_search_slot_and_keep_their_recordings(store):
    for video, title, duration in [
        ('original', 'Offshore', 553), ('reissue', 'Offshore', 553),
        ('longer', 'Offshore', 600), ('live', 'Offshore (Live)', 553),
        ('unrelated', 'Offshore', 553),
    ]:
        store.tracks.upsert_track(video, title, 'Chicane', video, duration, True,
                                  album_browse_id='release-' + video, artist_browse_id='chicane-channel')
    store.artists.ensure_artist('Artist alias', provider='youtube', provider_id='chicane-channel')
    for video in ('reissue', 'longer', 'live'):
        store.tracks.edit_recording_relationships(video, 'link', now=20, kind='version_group',
                                                  other_video='original')

    for query in ('offshore', 'chicane', 'Artist alias'):
        rows = _section(store.search.omni_search(query, per_section=4), 'songs')
        assert {row['video_id'] for row in rows} == {'original', 'longer', 'live', 'unrelated'}
    members = store.tracks.recording_relationships('original')['group_members']
    assert any(row['video_id'] == 'reissue' for group in members.values() for row in group)
    link = next(row for row in store.tracks.recording_relationships('reissue')['relationships']
                if row['kind'] == 'version_group' and row['status'] == 'accepted')
    store.tracks.edit_recording_relationships('reissue', 'split', relationship=link['id'], now=30)
    assert len(_section(store.search.omni_search('offshore'), 'songs')) == 5


def test_song_search_matches_reordered_title_artist_and_apostrophes(store):
    store.tracks.upsert_track('bon-song', 'It’s My Life', 'Bon Jovi')
    store.tracks.upsert_track('bon-prayer', "Livin' On A Prayer", 'Bon Jovi')
    store.tracks.upsert_track('cover-song', "It's My Life (Bon Jovi cover)", 'Other artist')
    store.tracks.upsert_track('unrelated', 'My Life', 'Another artist')
    store.tracks.upsert_track('infix', 'Tree of Life', 'Tommy Baynen')
    for query in ('bon jovi my life', "IT'S MY LIFE bon", 'life jovi my bon', 'bon jov my lif'):
        rows = _section(store.search.omni_search(query), 'songs')
        assert rows[0]['video_id'] == 'bon-song'
        assert all(row['video_id'] != 'unrelated' for row in rows)
    assert _section(store.search.omni_search('bon jovi prayer'), 'songs')[0]['video_id'] == 'bon-prayer'
    assert all(row['video_id'] != 'infix' for row in _section(store.search.omni_search('my life'), 'songs'))


def test_same_name_artists_keep_distinct_links_and_primary_pivots(store):
    iid = store.accounts.upsert_account("main", None, True)
    entries = []
    for video, title, provider in [("one", "First song", "channel1"),
                                   ("two", "Second song", "channel2"),
                                   ("extra", "First artist encore", "channel1")]:
        tid = store.tracks.upsert_track(video, title, "Homonym", provider, 200,
            album_browse_id=provider, credits=[{"name": "Homonym", "id": provider}])
        entries.append(tid)
    first, second = [store.artists.track_credits(t)[0]["artist_id"] for t in entries[:2]]
    playlists = []
    for title, tid in [("First playlist", entries[0]), ("Second playlist", entries[1])]:
        pid = store.playlists.upsert_playlist(iid, title, title, 1, "h", 0)
        store.playlists.set_playlist_tracks(pid, [tid])
        playlists.append(pid)

    result = store.search.omni_search("homonym")
    artists = _section(result, "artist")
    assert [(r["label"], r["artist_id"], r["href"]) for r in artists] == [
        ("Homonym", first, f"/artist?artist_id={first}"),
        ("Homonym", second, f"/artist?artist_id={second}")]
    assert store.artists.resolve("Homonym") is None
    for row, expected in zip(artists, ["First song", "Second song"]):
        assert store.artists.get_artist(row["artist_id"])["name"] == "Homonym"
        assert expected in {s["title"] for s in store.charts.artist_songs(row["artist_id"])}
    assert result["primary_artist"]["artist_id"] == first
    assert {r["label"] for r in _section(result, "songs")} == {"First song", "First artist encore", "Second song"}
    assert [r["href"] for r in _section(result, "albums_by")] == ["/album?browse=channel1"]
    assert [r["href"] for r in _section(result, "playlists_featuring")] == [f"/playlist/{playlists[0]}"]


def test_collaboration_is_found_under_each_ordered_artist_credit(store):
    iid = store.accounts.upsert_account("main", None, True)
    tid = store.tracks.upsert_track("duet", "Together", "Alpha & Beta", "Joint album", 200,
        album_browse_id="joint", credits=[{"name": "Alpha", "id": "a"}, {"name": "Beta", "id": "b"}])
    pid = store.playlists.upsert_playlist(iid, "joint-playlist", "Duets", 1, "h", 0)
    store.playlists.set_playlist_tracks(pid, [tid])
    for name in ["Alpha", "Beta"]:
        result = store.search.omni_search(name)
        assert [r["label"] for r in _section(result, "artist")] == [name]
        assert [r["label"] for r in _section(result, "songs")] == ["Together"]
        assert _section(result, "songs")[0]["sub"] == "Alpha & Beta"
        assert [r["href"] for r in _section(result, "albums_by")] == ["/album?browse=joint"]
        assert [r["href"] for r in _section(result, "playlists_featuring")] == [f"/playlist/{pid}"]
    assert not _section(store.search.omni_search("Alpha & Beta"), "artist")


def test_artist_alias_matches_preserve_canonical_identity_and_label(store):
    tid = store.tracks.upsert_track("v", "Song", "Canonical", None, 200,
        credits=[{"name": "Canonical", "id": "channel"}])
    artist_id = store.artists.track_credits(tid)[0]["artist_id"]
    store.artists.ensure_artist("Alias 100%", provider="youtube", provider_id="channel")
    result = store.search.omni_search("Alias 100%")
    assert result["primary_artist"]["artist_id"] == artist_id
    assert [r["label"] for r in _section(result, "artist")] == ["Canonical"]
    assert [r["label"] for r in _section(result, "songs")] == ["Song"]
    assert not _section(store.search.omni_search("Alias 100_"), "artist")


def test_saved_album_credits_are_searchable_without_library_tracks(store):
    store.collection.add_saved_album({"browse": "saved", "title": "Saved duet", "artist": "Alpha & Beta",
        "credits": [{"name": "Alpha", "id": "a"}, {"name": "Beta", "id": "b"}]})
    store.artists.ensure_artist("Uncollected artist", provider="youtube", provider_id="uncollected")
    for name in ["Alpha", "Beta"]:
        result = store.search.omni_search(name)
        assert result["primary_artist"]["name"] == name
        assert [r["href"] for r in _section(result, "albums_by")] == ["/album?browse=saved"]
        assert not _section(result, "songs")
    assert not _section(store.search.omni_search("Uncollected"), "artist")


def test_reconciled_artist_search_uses_surviving_identity_only(store):
    tid = store.tracks.upsert_track("old", "Old song", "Alias", None, 200)
    old = store.artists.track_credits(tid)[0]["artist_id"]
    known = store.tracks.upsert_track("known", "Known song", "Canonical", None, 200,
        credits=[{"name": "Canonical", "id": "channel"}])
    target = store.artists.track_credits(known)[0]["artist_id"]
    store.tracks.upsert_track("old", "Old song", "Alias", None, 200,
        credits=[{"name": "Alias", "id": "channel"}])
    assert store.artists.resolve(old) == target
    result = store.search.omni_search("Alias")
    assert [r["artist_id"] for r in _section(result, "artist")] == [target]
    assert {r["label"] for r in _section(result, "songs")} == {"Old song", "Known song"}


def test_generated_playlists_excluded(store):
    iid = _seed(store)
    gen = store.playlists.upsert_playlist(iid, "PLGEN", "Ritmo Generated", 1, "h3", 0.0)
    r = store.tracks.upsert_track("g1", "Auto", "Ritmo", "Sierra", None)
    store.playlists.set_playlist_tracks(gen, [r])
    store.playlists.set_playlist_group("PLGEN", "Generated")
    store.playlists.mark_generated_playlist('PLGEN')
    res = store.search.omni_search("ritmo")
    labels = [row["label"] for s in res["sections"]
              for row in s["rows"] if s["kind"] in ("playlists", "playlists_featuring")]
    assert "Ritmo Generated" not in labels


def test_like_wildcards_are_escaped(store):
    iid = store.accounts.upsert_account("main", None, True)
    store.tracks.upsert_track("x1", "100%", "Sleaford Mods", "", None)
    store.tracks.upsert_track("x2", "anything", "Other", "", None)
    res = store.search.omni_search("100%")        # the % must be literal, not "match-all"
    songs = next((s for s in res["sections"] if s["kind"] == "songs"), None)
    labels = [r["label"] for r in songs["rows"]] if songs else []
    assert labels == ["100%"]


def test_artist_and_direct_song_matches_share_one_section(store):
    """Artist and title matches describe the same recordings, not separate result types."""
    iid = store.accounts.upsert_account("main", None, True)

    # "Zola" is the primary artist (most tracks => pivot artist).
    # Track "zola anthem" by Zola: matches the query "zola" both as artist AND by title.
    t_overlap = store.tracks.upsert_track("z1", "zola anthem", "Zola", "LP", None,
                                   album_browse_id="MPREb_zola")
    # A second Zola track (no title match) just to make Zola the clear primary.
    store.tracks.upsert_track("z2", "side b", "Zola", "LP", None,
                       album_browse_id="MPREb_zola")
    # Playlist titled "Zola Sessions" that features Zola (contains t_overlap):
    # matches "zola" both under "Playlists featuring" AND by title.
    pl_overlap = store.playlists.upsert_playlist(iid, "PLZ", "Zola Sessions", 1, "hz", 0.0)
    store.playlists.set_playlist_tracks(pl_overlap, [t_overlap])

    res = store.search.omni_search("zola")
    assert res["primary_artist"]["name"] == "Zola"

    song_sections = [s for s in res['sections'] if any(row['type'] == 'track' for row in s['rows'])]
    assert len(song_sections) == 1
    assert song_sections[0]['title'] == 'Songs'
    assert {row['video_id'] for row in song_sections[0]['rows']} == {'z1', 'z2'}
    assert len(song_sections[0]['rows']) == 2

    # Collect pids in "playlists_featuring" and "playlists" sections.
    featuring_section = next((s for s in res["sections"] if s["kind"] == "playlists_featuring"), None)
    playlists_section = next((s for s in res["sections"] if s["kind"] == "playlists"), None)

    # The overlapping playlist must appear under playlists_featuring.
    assert featuring_section is not None
    featuring_pids = {r["href"].rsplit("/", 1)[1] for r in featuring_section["rows"]}
    assert str(pl_overlap) in featuring_pids, (
        "Overlapping playlist should be in playlists_featuring section"
    )

    # The same playlist must NOT appear in the direct playlists section.
    if playlists_section:
        playlists_pids = {r["href"].rsplit("/", 1)[1] for r in playlists_section["rows"]}
        assert str(pl_overlap) not in playlists_pids, (
            "Overlapping playlist should be de-duped out of direct playlists section"
        )
