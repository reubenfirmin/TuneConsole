"""DAO suite for CollectionRepo (saved-album CRUD + aggregate library views)."""


def _album(browse, **kw):
    return {"browse": browse, "title": kw.get("title", "T"), "artist": kw.get("artist", "A"),
            "year": kw.get("year"), "type": kw.get("type", "Album"), "thumbnail": kw.get("thumbnail")}


def test_playback_source_uses_exact_playlist_and_prefers_master_copy(store):
    other = store.accounts.upsert_account("other", None, False)
    master = store.accounts.upsert_account("main", None, True)
    store.playlists.upsert_playlist(other, "PL1", "Other copy", 1, "h", 0)
    pid = store.playlists.upsert_playlist(master, "PL1", "Playing mix", 1, "h", 0)
    unrelated = store.playlists.upsert_playlist(master, "PL2", "Also contains song", 1, "h", 0)
    tid = store.tracks.upsert_track("v1", "Song", "Artist", "Release", 200, album_browse_id="MPRE_album")
    store.playlists.set_playlist_tracks(unrelated, [tid])
    assert store.collection.playback_source("PL1", "v1", "MPRE_album") == {
        "kind": "playlist", "id": pid, "title": "Playing mix"}
    assert store.collection.playback_source("PL_unknown", "v1", "MPRE_album") is None
    assert store.collection.playback_source(None, "unknown") is None


def test_saved_album_crud(store):
    store.collection.add_saved_album(_album("B1", title="One", artist="Alpha"))
    assert store.collection.saved_album_ids() == {"B1"}
    assert store.collection.collection_albums() == []
    store.collection.add_saved_album(_album("B2", title="Two", artist="Beta"))
    assert store.collection.saved_album_ids() == {"B1", "B2"}
    # sorted by artist then title
    assert [a["browse"] for a in store.collection.get_saved_albums()] == ["B1", "B2"]
    store.collection.remove_saved_album("B1")
    assert store.collection.saved_album_ids() == {"B2"}


def test_saved_albums_recency_newest_play_per_album(store):
    from yt_playlist.util.matching import identity_key
    iid = store.accounts.upsert_account("me", None, True)
    store.collection.add_saved_album(_album("HOT", title="Hot"))
    store.collection.add_saved_album(_album("COLD", title="Cold"))
    store.collection.add_saved_album(_album("NEVER", title="Never"))
    # HOT: two tracks, played at 100 and 300 -> album's newest play is 300
    store.tracks.upsert_track("vh1", "H1", "AH", None, None, album_browse_id="HOT")
    store.tracks.upsert_track("vh2", "H2", "AH", None, None, album_browse_id="HOT")
    store.history.import_listening_events(iid,[(identity_key('H1','AH'),'vh1',100.0),
                                             (identity_key('H2','AH'),'vh2',300.0)])
    # COLD: one track, played once long ago
    store.tracks.upsert_track("vc1", "C1", "AC", None, None, album_browse_id="COLD")
    store.history.import_listening_events(iid,[(identity_key('C1','AC'),'vc1',50.0)])
    # NEVER: a track exists in the library but was never played
    store.tracks.upsert_track("vn1", "N1", "AN", None, None, album_browse_id="NEVER")

    rec = store.collection.saved_albums_recency()
    assert rec["HOT"] == 300.0       # newest play across the album's tracks
    assert rec["COLD"] == 50.0
    assert rec["NEVER"] is None      # never played -> coldest
    store.collection.add_saved_album(_album('TRACKLESS'))
    for include_generated in (False, True):
        complete = store.collection.saved_albums_recency(include_generated=include_generated)
        selected = store.collection.saved_albums_recency(include_generated=include_generated,
            browse_ids=['HOT', 'NEVER', 'TRACKLESS', 'MISSING', 'HOT'])
        assert selected == {key: complete[key] for key in ('HOT', 'NEVER', 'TRACKLESS')}
        assert store.collection.saved_albums_recency(include_generated=include_generated, browse_ids=[]) == {}


def test_replace_saved_albums_is_wholesale(store):
    store.collection.add_saved_album(_album("OLD"))
    store.collection.replace_saved_albums([_album("N1"), _album("N2"), {"title": "no-browse"}])
    assert store.collection.saved_album_ids() == {"N1", "N2"}   # OLD gone, browse-less skipped


def test_collection_albums_aggregates_plays_and_playlists(store):
    iid = store.accounts.upsert_account("me", None, True)
    p1 = store.playlists.upsert_playlist(iid, "PL1", "List 1", 0, "h", 0.0)
    p2 = store.playlists.upsert_playlist(iid, "PL2", "List 2", 0, "h", 0.0)
    t = store.tracks.upsert_track("v1", "Song", "Artist", "The Album", 200, album_browse_id="B1")
    store.playlists.set_playlist_tracks(p1, [t])
    store.playlists.set_playlist_tracks(p2, [t])                          # same track in two playlists
    store.history.record_history_plays(iid, 1.0, [store.tracks.catalog_subject(t)['identity_key']],
                                       source_timezone="UTC")
    albums = store.collection.collection_albums()
    alb = next(a for a in albums if a["album"] == "The Album")
    assert alb["artist"] == "Artist" and alb["songs"] == 1 and alb["n_pls"] == 2 and alb["plays"] == 1


def test_collection_albums_counts_every_song_on_the_album(store):
    from yt_playlist.library.album_catalog import remember_album

    iid = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.upsert_playlist(iid, 'P1', 'One', 0, 'h', 0)
    kept = store.tracks.upsert_track('a', 'A', 'Artist', 'Album', 100, album_browse_id='release')
    remember_album(store, 'release', {'title': 'Album', 'artists': [{'name': 'Artist'}], 'trackCount': 3,
        'tracks': [{'videoId': video, 'title': video.upper()} for video in ('a', 'b', 'c')]})
    store.playlists.set_playlist_tracks(playlist, [kept])
    store.history.record_history_plays(iid, 1.0, ['b|artist'], source_timezone='UTC')

    for playable_only in (False, True):
        [album] = store.collection.collection_albums(playable_only=playable_only)
        assert (album['songs'], album['plays'], album['n_pls']) == (3, 1, 1)


def test_collection_albums_local_file_list_does_not_replace_the_albums_songs(store):
    owned = store.tracks.upsert_track('a', 'A', 'Artist', 'Album', 100, album_browse_id='release')
    for video in ('b', 'c'):
        store.tracks.upsert_track(video, video.upper(), 'Artist', 'Album', 100, album_browse_id='release')
    album = store.collection.album_id('release')
    with store.conn:
        store.conn.execute("INSERT INTO album_provider_ids(album_id,provider,provider_id,is_primary) "
                           "VALUES (?,'local','local-album',1)", (album,))
    from yt_playlist.repos import album_tracklists

    with store.conn:
        listing = album_tracklists.begin(store.conn, album, 'local-album', provider='local',
                                         expected_count=1, fetched_at=1.0)
        album_tracklists.occurrence(store.conn, listing, entry_id=owned, position=0)
        album_tracklists.finish(store.conn, listing, complete=True)
    with store.conn:
        assert store.conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?', (album,)).fetchone()[0]

    [row] = store.collection.collection_albums()
    assert (row['album'], row['songs']) == ('Album', 3)


def test_collection_albums_composes_artwork_unique_playlists_credits_and_listening_order(store):
    iid = store.accounts.upsert_account('main', None, True)
    first = store.playlists.upsert_playlist(iid, 'P1', 'One', 0, 'h', 0)
    second = store.playlists.upsert_playlist(iid, 'P2', 'Two', 0, 'h', 0)
    quiet = store.tracks.upsert_track('a', 'A', 'Artist', 'Quiet', 100, album_browse_id='B1')
    cover = store.tracks.upsert_track('b', 'B', 'Artist', 'Quiet', 100, album_browse_id='B1',
                                      thumbnail='/cover')
    heard = store.tracks.upsert_track('c', 'C', 'Artist', 'Heard', 100, album_browse_id='B2')
    store.playlists.set_playlist_tracks(first, [quiet, cover, heard])
    store.playlists.set_playlist_tracks(second, [cover])
    store.history.record_history_plays(iid, 1.0, ['c|artist'], source_timezone='UTC')

    albums = store.collection.collection_albums()
    assert [(a['browse'], a['songs'], a['plays'], a['n_pls'], a['thumb']) for a in albums] == [
        ('B2', 1, 1, 1, None), ('B1', 2, 0, 2, '/cover')]
    artist = store.artists.resolve('Artist')
    assert all([credit['artist_id'] for credit in a['artist_credits']] == [artist] for a in albums)


def test_legacy_album_label_is_not_counted_as_another_release(store):
    from yt_playlist.repos import album_tracklists

    iid = store.accounts.upsert_account('me', None, True)
    playlist = store.playlists.upsert_playlist(iid, 'P', 'Mix', 1, 'h', 0)
    entry = store.tracks.upsert_track('v', 'Song', 'Artist', 'Release', 100, album_browse_id='B1')
    store.playlists.set_playlist_tracks(playlist, [entry])
    # Reproduce a historical refresh that created a second title-only album for
    # an exact video already attached to the identified release.
    artist_id = store.artists.resolve('Artist')
    with store.conn:
        legacy = store.conn.execute(
            'INSERT INTO albums(title,artist,metadata_rank) VALUES (?,?,0)', ('Release', 'Artist')).lastrowid
        store.conn.execute('INSERT INTO album_artists VALUES (?,0,?,?)', (legacy, artist_id, 'Artist'))
        album_tracklists.associate(store.conn, legacy, entry, 'youtube')
    album, = store.collection.artist_albums('Artist')
    assert (album['browse'], album['songs'], album['n_pls'], album['saved']) == ('B1', 1, 1, False)
    assert [a['browse'] for a in store.collection.collection_albums()] == ['B1']
    artist, = store.collection.collection_artists()
    assert (artist['songs'], artist['n_albums'], artist['n_pls']) == (1, 1, 1)
    assert store.charts.corpus_distribution('album') == {f'@album:{album["id"]}': 1}
    assert store.charts.album_labels() == {f'@album:{album["id"]}': 'Release'}


def test_unresolved_album_labels_stay_on_tracks_and_are_not_singles(store):
    store.tracks.upsert_track('v', 'Song', 'Artist', 'Unresolved album', 100)
    store.tracks.upsert_track('single', 'Single', 'Artist', None, 100)
    album, = store.collection.artist_albums('Artist')
    assert album['album'] == 'Singles / no album' and album['songs'] == 1
    assert {t['title'] for t in store.charts.artist_songs('Artist')} == {'Song', 'Single'}


def test_collection_artists_includes_saved_album_tracks_without_playlists(store):
    iid = store.accounts.upsert_account("me", None, True)
    store.collection.add_saved_album(_album("B1", title="The Album", artist="Artist"))
    store.tracks.upsert_track("v1", "Song", "Artist", "The Album", 200,
                       album_browse_id="B1", thumbnail="/cover.png")
    store.history.record_history_plays(iid, 1.0, ["song|artist", "song|artist"], source_timezone="UTC")

    assert store.collection.collection_artists() == [{
        "artist": "Artist", "artist_id":store.artists.resolve('Artist'), "browse": None, "songs": 1, "plays": 1,
        "n_albums": 1, "n_pls": 0, "thumbnail": "/cover.png"}]


def test_collection_artists_does_not_cross_scan_recordings_and_credits(store):
    from yt_playlist.repos.album_catalog import observe
    from yt_playlist.core.activity import interrupt_query
    from yt_playlist.repos.artist_catalog import ensure

    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.upsert_playlist(account, 'PL', 'Library', 0, 'h', 0)
    entries = list(range(1, 601))
    with store.conn:
        artist = ensure(store.conn, 'Artist')
        store.conn.executemany('INSERT INTO recordings(id,identity_key,title,artist) VALUES (?,?,?,?)',
            [(entry, f'song {entry}|artist', f'Song {entry}', 'Artist') for entry in entries])
        store.conn.executemany("INSERT INTO track_sources(id,recording_id,video_id,title,artist,source_type) VALUES (?,?,?,?,?,'youtube')",
            [(entry, entry, f'v{entry}', f'Song {entry}', 'Artist') for entry in entries])
        from yt_playlist.repos import source_metadata, track_sources
        source_metadata.refresh_entries(store.conn, entries)
        track_sources.save_to_library(store.conn, entries, 1, origin='fixture')
        store.conn.executemany("INSERT INTO entry_artists VALUES (?,0,?,'Artist','fixture')",
            [(entry, artist) for entry in entries])
        album = observe(store.conn, 'B', title='Library album', artist='Artist', rank=1)
        store.conn.executemany("INSERT INTO album_item_observations(album_id,entry_id,provider) VALUES (?,?,'youtube')",
            [(album, entry) for entry in entries])
    store.playlists.set_playlist_tracks(playlist, entries)
    steps = 0

    def bounded_work():
        nonlocal steps
        steps += 1000
        return int(steps > 1_000_000)

    # Bound SQLite work instead of wall time: busy machines must not make the
    # regression flaky, and a quadratic join must not wait for a request timeout.
    with store._lock:
        store.conn.set_progress_handler(bounded_work, 1000)
        try:
            result, = store.collection.collection_artists()
        finally:
            store.conn.set_progress_handler(interrupt_query, 1000)
    assert result['artist_id'] == artist
    assert (result['songs'], result['n_pls'], result['n_albums'], result['plays']) == (600, 1, 1, 0)


def test_collection_artists_merges_saved_albums_without_double_counting_songs(store):
    iid = store.accounts.upsert_account("me", None, True)
    p1 = store.playlists.upsert_playlist(iid, "PL1", "List 1", 0, "h", 0.0)
    p2 = store.playlists.upsert_playlist(iid, "PL2", "List 2", 0, "h", 0.0)
    track = store.tracks.upsert_track("v1", "Song", "Artist", "Original", 200,
                               artist_browse_id="UC_artist", album_browse_id="B1")
    store.playlists.set_playlist_tracks(p1, [track])
    store.playlists.set_playlist_tracks(p2, [track])
    # A verified second release can contain the same song, with the same credited provider artist.
    other = store.tracks.upsert_track("v2", "Song", "Artist", "Compilation", 200, album_browse_id="B2",
                                     artist_browse_id='UC_artist')
    store.tracks.associate_youtube_item('v2',store.tracks.catalog_subject(track)['recording_id'],
                                source='fixture_verified',evidence={'recording':'same performance'},now=1)
    store.tracks.upsert_track("v3", "Album only", "Artist", "Compilation", 200, album_browse_id="B2",
                             artist_browse_id='UC_artist')
    store.collection.add_saved_album(_album("B1", title="Original", artist="Artist"))
    store.collection.add_saved_album(_album("B2", title="Compilation", artist="Artist"))
    store.history.record_history_plays(iid, 1.0,
        [store.tracks.catalog_subject(track)['identity_key'], "album only|artist"], source_timezone="UTC")

    artist, = store.collection.collection_artists()
    assert artist["browse"] == "UC_artist"
    assert (artist["songs"], artist["n_albums"], artist["n_pls"], artist["plays"]) == (2, 2, 2, 2)


def test_collection_artists_includes_saved_album_metadata_before_tracks_arrive(store):
    store.collection.add_saved_album(_album("B1", title="One", artist="Artist", thumbnail="/cover.png"))
    store.collection.add_saved_album(_album("B2", title="Two", artist="Artist"))
    store.collection.add_saved_album(_album("B3", artist=""))
    store.collection.add_saved_album(_album("B4", artist=None))

    assert store.collection.collection_artists() == [{
        "artist": "Artist", "artist_id":store.artists.resolve('Artist'), "browse": None, "songs": 0, "plays": 0,
        "n_albums": 2, "n_pls": 0, "thumbnail": "/cover.png"}]


def test_collection_artists_excludes_unsaved_album_tracks_and_keeps_playlist_artists(store):
    iid = store.accounts.upsert_account("me", None, True)
    playlist = store.playlists.upsert_playlist(iid, "PL1", "Mix", 0, "h", 0.0)
    track = store.tracks.upsert_track("v1", "Song", "Playlist artist", "One", 200, album_browse_id="B1")
    store.playlists.set_playlist_tracks(playlist, [track])
    store.tracks.upsert_track("v2", "Other", "Album artist", "Two", 200, album_browse_id="B2")
    store.tracks.upsert_track("v3", "Cached", "Unowned artist", "Three", 200, album_browse_id="B3")
    store.collection.add_saved_album(_album("B1", title="One", artist="Playlist artist"))
    store.collection.add_saved_album(_album("B2", title="Two", artist="Album artist"))
    assert {a["artist"] for a in store.collection.collection_artists()} == {"Playlist artist", "Album artist"}

    store.collection.remove_saved_album("B1")
    store.collection.remove_saved_album("B2")
    assert [a["artist"] for a in store.collection.collection_artists()] == ["Playlist artist"]


def test_collection_artists_keeps_same_named_artists_and_releases_distinct(store):
    store.collection.add_saved_album(_album("B1", title="Self-titled", artist="Shared Name"))
    store.collection.add_saved_album(_album("B2", title="Self-titled", artist="Shared Name"))
    store.collection.add_saved_album(_album("B3", title="Self-titled", artist="Shared Name"))
    store.tracks.upsert_track("v1", "One", "Shared Name", "Self-titled", 200,
                       artist_browse_id="UC_first", album_browse_id="B1")
    store.tracks.upsert_track("v2", "Two", "Shared Name", "Self-titled", 200,
                       artist_browse_id="UC_second", album_browse_id="B2")
    store.tracks.upsert_track("v3", "Three", "Shared Name", "Self-titled", 200,
                       artist_browse_id="UC_first", album_browse_id="B3")

    artists = {a["browse"]: a for a in store.collection.collection_artists()}
    assert set(artists) == {"UC_first", "UC_second"}
    assert (artists["UC_first"]["songs"], artists["UC_first"]["n_albums"]) == (2, 2)
    assert (artists["UC_second"]["songs"], artists["UC_second"]["n_albums"]) == (1, 1)


def test_artist_browse_id_requires_unambiguous_identity(store):
    store.accounts.upsert_account("me", None, True)
    store.tracks.upsert_track("v1", "S1", "Artist", "Al", 100, artist_browse_id="CH_A")
    store.tracks.upsert_track("v2", "S2", "Artist", "Al", 100, artist_browse_id="CH_A")
    store.tracks.upsert_track("v3", "S3", "Artist", "Al", 100, artist_browse_id="CH_B")
    assert store.collection.artist_browse_id("Artist") is None
    aid = store.conn.execute("SELECT artist_id FROM artist_provider_ids WHERE provider_id='CH_A'").fetchone()[0]
    assert store.collection.artist_browse_id(aid) == 'CH_A'
    assert store.collection.artist_browse_id("Nobody") is None
