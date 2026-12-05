"""Task 6 (#53): per-pool view methods feeding the Tools screen (stats + GC date)."""


def test_track_view_has_stats_and_gc_at(store):
    s = store
    s.discovery.upsert_discovered_track("a|x", "v1", "Song", "Artist", "Alb", None, "house", "2020", "r", 100.0)
    s.discovery.mark_offered("track", ["a|x"], 200.0)
    rows = {r["identity_key"]: r for r in s.discovery.discovery_track_view(1000.0, gc_days=30)}
    r = rows["a|x"]
    assert r["found_at"] == 100.0 and r["offered_count"] == 1
    assert r["gc_at"] == 200.0 + 30 * 86400
    assert r["plays"] == 0 and r["playlists"] == 0 and r["title"] == "Song"


def test_unshown_track_has_no_expiry_date(store):
    s = store
    s.discovery.upsert_discovered_track("a|x", "v1", "Song", "Artist", "Alb", None, None, None, "r", 100.0)
    r = s.discovery.discovery_track_view(1000.0, gc_days=30)[0]
    assert r["gc_at"] is None


def test_album_and_artist_views(store):
    s = store
    s.discovery.upsert_discovered_album("b1", "Artist", "Album", "2020", None, 100.0, genre="house")
    s.discovery.upsert_discovered_artist("Artist", 0.5, None, None, None, 100.0, genre="house")
    s.discovery.mark_offered("album", ["b1"], 200.0)
    s.discovery.mark_offered("artist", ["Artist"], 200.0)
    alb = s.discovery.discovery_album_view(1000.0, gc_days=30)[0]
    art = s.discovery.discovery_artist_view(1000.0, gc_days=30)[0]
    assert alb["title"] == "Album" and alb["offered_count"] == 1 and alb["gc_at"] == 200.0 + 30 * 86400
    assert art["artist"] == "Artist" and art["offered_count"] == 1 and art["gc_at"] == 200.0 + 30 * 86400


def test_album_counts_positions_and_plays_without_duplicate_source_membership(store):
    account = store.accounts.upsert_account('main', None, True)
    first = store.tracks.upsert_track('first', 'First', 'Artist', None, 10)
    alternate = store.tracks.upsert_track('alternate', 'First', 'Artist', None, 10)
    second = store.tracks.upsert_track('second', 'Second', 'Artist', None, 10)
    store.tracks.associate_youtube_item('alternate', store.tracks.catalog_subject(first)['recording_id'],
        source='verified', evidence={'same_recording': True}, now=1)
    store.collection.cache_album_tracklist('album', 'Album', 'Artist', None, [], entries=[
        {'entry_id': first}, {'entry_id': second}, {'entry_id': first}])
    store.discovery.upsert_discovered_album('album', 'Artist', 'Album', '2020', None, 1)
    for name, tracks in [('One', [first, alternate, second]), ('Two', [alternate])]:
        playlist = store.playlists.upsert_playlist(account, name, name, len(tracks), 'hash', 1)
        store.playlists.set_playlist_tracks(playlist, tracks)
    store.history.import_play_events(account, [
        ('first|artist', 'first', 100000), ('first|artist', 'alternate', 100100),
        ('first|artist', 'first', 200000), ('second|artist', 'second', 100000)])

    row = store.discovery.discovery_album_view(300000, gc_days=30)[0]
    assert row['song_count'] == 3
    assert row['plays'] == 4
    assert row['playlists'] == 2


def test_album_without_full_tracklist_has_unknown_total_and_known_engagement(store):
    account = store.accounts.upsert_account('main', None, True)
    first = store.tracks.upsert_track('first', 'First', 'Artist', None, 10,
                                      album_browse_id='album')
    store.discovery.upsert_discovered_album('album', 'Artist', 'Album', None, None, 1)
    store.discovery.upsert_discovered_album('empty', 'Artist', 'Unknown album', None, None, 1)
    playlist = store.playlists.upsert_playlist(account, 'P', 'Mix', 1, 'hash', 1)
    store.playlists.set_playlist_tracks(playlist, [first])
    store.history.import_play_events(account, [('first|artist', 'first', 100000)])

    rows = {row['browse_id']: row for row in store.discovery.discovery_album_view(200000, gc_days=30)}
    assert rows['album']['song_count'] is None
    assert rows['album']['plays'] == rows['album']['playlists'] == 1
    assert rows['empty']['song_count'] is None
    assert rows['empty']['plays'] == rows['empty']['playlists'] == 0


def test_album_total_uses_latest_advertised_partial_without_publishing_it(store):
    store.discovery.upsert_discovered_album('album', 'Artist', 'Album', None, None, 1)
    for total in (15, 12):
        store.collection.cache_partial_album('album', 'Album', 'Artist', None, [], expected_count=total)
    store.collection.cache_partial_album('album', 'Album', 'Artist', None, [])
    assert store.discovery.discovery_album_view(1000, gc_days=30)[0]['song_count'] == 12
    assert not store.collection.has_published_album_tracklist('album')
    entry = store.tracks.observe_track_entry('first', 'First', 'Artist', album='Album', album_browse_id='album')
    store.collection.cache_album_tracklist('album', 'Album', 'Artist', None, [], entries=[{'entry_id': entry}])
    store.collection.cache_partial_album('album', 'Album', 'Artist', None, [], expected_count=20)
    assert store.discovery.discovery_album_view(1000, gc_days=30)[0]['song_count'] == 1


def test_track_plays_count_occurrences_including_generated_and_alternate_sources(store):
    account = store.accounts.upsert_account('Main', None, True)
    key = store.discovery.upsert_discovered_track(
        'song|artist', 'first', 'Song', 'Artist', '', None, None, None, 'discovery', 10)
    first = store.tracks.recording_for_source('first')
    store.tracks.upsert_track('alternate', 'Song', 'Artist', None, 10)
    store.tracks.associate_youtube_item('alternate', first,
        source='verified', evidence={'same_recording': True}, now=1)
    store.history.record_history_plays(account, 50, [key], source_timezone='UTC')
    assert store.discovery.discovery_track_view(60, 30)[0]['plays'] == 0
    store.history.import_play_events(account, [(key, 'first', 100), (key, 'alternate', 400)])
    store.history.record_play_event(account, key, 'first', 700, context_choice=True, playlist_ytm_id='on-air')
    row = store.discovery.discovery_track_view(1000, 30)[0]
    assert row['plays'] == 3
