import io
import json
import zipfile

import pytest

from tests.conftest import FakeClient, _track
from tests.playlist_support import playlist_videos
from tests.store_fixture_support import bounded_consumer_schema
from tests.test_playlist_mirroring import settle_mirror
from yt_playlist.composition.store import Store
from yt_playlist.library.spotify_library import (SpotifyLibraryFormatError,
                                                  find_album_candidates,
                                                  import_spotify_library,
                                                  load_spotify_library,
                                                  prepare_spotify_library)


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema):
    return _pristine_empty_schema


@pytest.fixture(autouse=True)
def disable_periodic_library_sync(monkeypatch):
    """Library import checks do not construct an HTTP application."""
    from yt_playlist.providers import spotify
    monkeypatch.setattr(spotify, 'track_metadata', lambda uri: None)


def _zip(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, value in files.items():
            archive.writestr(name, json.dumps(value))
    return out.getvalue()


def _account_zip():
    return _zip({
        "Spotify Account Data/Playlist1.json": {"playlists": [{
            "name": "Road songs", "description": None, "items": [
                {"track": {"trackName": "Song", "artistName": "Artist",
                           "albumName": "Record", "trackUri": "spotify:track:1"}},
                {"track": {"trackName": "Missing", "artistName": "Nobody",
                           "albumName": "Nowhere", "trackUri": "spotify:track:2"}},
                {"episode": {"episodeName": "Podcast"}},
            ]}]},
        "Spotify Account Data/YourLibrary.json": {"albums": [
            {"artist": "Album Artist", "album": "Saved Record", "uri": "spotify:album:1"},
            {"artist": "Nobody", "album": "Missing Record", "uri": "spotify:album:2"},
        ], "tracks": []},
    })


class LibraryClient(FakeClient):
    def __init__(self):
        super().__init__(albums={"MPRE1": {
            "title": "Saved Record", "artists": [{"name": "Album Artist"}],
            "audioPlaylistId": "OLAK1", "type": "Album", "year": "2020",
            "thumbnails": []}})
        self.album_ratings = []

    def search(self, query, filter="songs", **options):
        if filter == "songs" and query == "Song Artist":
            track = {**_track("yt1", "Song", "Artist", album="Record"),
                     "thumbnails": [{"url": "https://example.com/song.jpg"}]}
            self._catalog[track["videoId"]] = track
            return [track]
        if filter == "albums":
            return [{"browseId": "MPRE1", "title": "Saved Record",
                     "artists": [{"name": "Album Artist"}]}]
        return []

    def rate_playlist(self, playlist_id, rating):
        self.album_ratings.append((playlist_id, rating))


def test_album_import_membership_and_markers_are_scoped_to_destination(store):
    first = store.accounts.upsert_account('first','brand',False)
    main = store.accounts.upsert_account('main',None,True)
    raw = _zip({'YourLibrary.json':{'albums':[
        {'artist':'Album Artist','album':'Saved Record','uri':'spotify:album:1'}]}})
    a,b = LibraryClient(),LibraryClient()
    assert import_spotify_library(store,raw,a,first,1)['albums_imported']==1
    assert import_spotify_library(store,raw,b,main,2)['albums_imported']==1
    assert a.album_ratings==b.album_ratings==[('OLAK1','LIKE')]
    assert import_spotify_library(store,raw,b,main,3)['albums_skipped']==1
    owners = store.collection.saved_album_owners('MPRE1')['MPRE1']
    assert {owner['account_id'] for owner in owners} == {first, main}


def test_account_data_parser_reads_playlists_and_albums_and_ignores_episodes():
    parsed = load_spotify_library(_account_zip())
    assert parsed["playlists"][0]["name"] == "Road songs"
    assert [t["title"] for t in parsed["playlists"][0]["tracks"]] == ["Song", "Missing"]
    assert parsed["albums"] == [
        {"title": "Saved Record", "artist": "Album Artist", "uri": "spotify:album:1"},
        {"title": "Missing Record", "artist": "Nobody", "uri": "spotify:album:2"},
    ]


def test_technical_log_zip_is_rejected():
    with pytest.raises(SpotifyLibraryFormatError):
        load_spotify_library(_zip({"Spotify Technical Log Information/Download.json": []}))


def test_library_import_creates_matches_and_is_idempotent(store):
    identity = store.accounts.upsert_account("main", None, True)
    client = LibraryClient()

    report = import_spotify_library(store, _account_zip(), client, identity, 1000.0)
    assert {k: v for k, v in report.items() if k != "details"} == {
        "playlists_found": 1, "playlists_imported": 1, "playlists_skipped": 0, "playlists_failed": 0,
        "tracks_imported": 1, "tracks_unmatched": 1,
        "albums_found": 2, "albums_imported": 1, "albums_skipped": 0,
        "albums_unmatched": 1,
    }
    assert report["details"]["playlists"] == [{
        "name": "Road songs", "status": "partial", "reason": "unresolved_tracks",
        "tracks_found": 2, "tracks_added": 1, "tracks_unmatched": 1,
    }]
    assert report["details"]["unmatched_tracks"] == [{
        "title": "Missing", "artist": "Nobody", "album": "Nowhere",
        "playlist": "Road songs", "spotify_url": "https://open.spotify.com/track/2", "reason": "unmatched",
    }]
    saved, missing = report["details"]["albums"]
    assert saved == {
        "title": "Saved Record", "artist": "Album Artist", "source_uri": "spotify:album:1",
        "spotify_url": "https://open.spotify.com/album/1", "status": "imported",
        "reason": "saved", "browse_id": "MPRE1"}
    assert {k: missing[k] for k in (
        "title", "artist", "source_uri", "spotify_url", "status", "reason")} == {
        "title": "Missing Record", "artist": "Nobody", "source_uri": "spotify:album:2",
        "spotify_url": "https://open.spotify.com/album/2", "status": "unmatched",
        "reason": "no_confident_match"}
    assert missing["candidates"][0]["browse_id"] == "MPRE1"
    assert missing["candidates"][0]["confident"] is False
    assert not client.created
    playlist, = store.playlists.get_playlists()
    assert settle_mirror(store.youtube, playlist.id, {identity: client}) == 'confirmed'
    assert client.created[0][1] == "Road songs"
    assert store.playlists.get_playlists()[0].thumbnail == "https://example.com/song.jpg"
    assert client.added == [(client.created[0][0], ["yt1"])]
    assert client.album_ratings == [("OLAK1", "LIKE")]
    assert store.collection.get_saved_albums()[0]["browse"] == "MPRE1"

    again = import_spotify_library(store, _account_zip(), client, identity, 1001.0)
    assert again["playlists_imported"] == 1 and again["playlists_skipped"] == 0
    assert again["albums_imported"] == 0 and again["albums_skipped"] == 1
    assert again["albums_unmatched"] == 1
    assert again["details"]["playlists"][0]["reason"] == "unresolved_tracks"
    assert again['tracks_imported'] == 0 and again['tracks_unmatched'] == 1
    assert again["details"]["albums"][0]["reason"] == "previously_imported"
    assert len(client.created) == 1 and len(client.album_ratings) == 1


def test_spotify_import_preserves_repeated_song_occurrences(store):
    from tests.test_playlist_mirroring import settle_mirror

    identity = store.accounts.upsert_account('main', None, True)
    client = SongClient()
    report = import_spotify_library(
        store, _playlists_zip(('Repeats', ['One', 'One', 'Two'])), client, identity, 100)

    assert report['playlists_imported'] == 1
    playlist, = store.playlists.get_playlists()
    expected = ['yt-One', 'yt-One', 'yt-Two']
    assert playlist_videos(store, playlist.id) == expected
    assert settle_mirror(store.youtube, playlist.id, {identity: client}) == 'confirmed'
    assert [track['videoId'] for track in client._tracks[client.created[0][0]]] == expected


def test_import_saves_the_performer_instead_of_a_user_upload_channel(store, monkeypatch):
    from yt_playlist.providers import spotify

    raw = _zip({'Playlist.json': {'playlists': [{'name': 'Current activity', 'items': [
        {'track': {'trackName': 'Psychic Attack', 'artistName': 'Rod Modell',
                   'albumName': 'Captagon', 'trackUri': 'spotify:track:psychic'}}]}]}})
    monkeypatch.setattr(spotify, 'track_metadata', lambda uri: {
        'title': 'Psychic Attack', 'artists': [{'name': 'Rod Modell'}], 'duration_s': 366.106})
    upload = {'videoId': 'nTPowpLULsw', 'title': 'ROD MODELL - Psychic Attack',
              'artists': [{'name': 'AIXELENT', 'id': 'UC-uploader',
                           'pageType': 'MUSIC_PAGE_TYPE_USER_CHANNEL'}],
              'duration_seconds': 373, 'videoType': 'MUSIC_VIDEO_TYPE_UGC'}

    class VideoClient(FakeClient):
        def search(self, query, filter='songs', **options):
            self._catalog[upload['videoId']] = upload
            return [upload] if filter == 'videos' else []

    account = store.accounts.upsert_account('main', None, True)
    client = VideoClient()
    from yt_playlist.controllers.youtube.music import YouTubeMusicAccess
    result = import_spotify_library(store, raw, YouTubeMusicAccess(client), account, 100)
    assert result['tracks_imported'] == 1 and result['tracks_unmatched'] == 0
    playlist, = store.playlists.get_playlists()
    assert playlist_videos(store, playlist.id) == ['nTPowpLULsw']
    saved = store.tracks.track_detail('nTPowpLULsw')
    assert saved['title'] == 'Psychic Attack'
    assert saved['artist'] == 'ROD MODELL'
    assert saved['mb_recording_id'] is None
    transfer, = store.settings.spotify_transfer_receipts(account).values()
    comparison, = [row for row in transfer['decisions'][0]['comparisons']
                    if row['video_id'] == upload['videoId']]
    assert comparison['provider_title'] == upload['title']
    assert comparison['provider_artists'] == upload['artists']
    assert comparison['metadata_basis'] == 'video_title'
    again = import_spotify_library(store, raw, client, account, 101)
    assert again['tracks_imported'] == 0
    assert not client.created and len(store.playlists.get_playlists()) == 1
    retained, = store.settings.spotify_transfer_receipts(account).values()
    assert retained['decisions'][0]['comparisons'] == transfer['decisions'][0]['comparisons']


@pytest.mark.parametrize('same_export', [False, True])
def test_playlist_duplicate_detection_preserves_song_counts(store, same_export):
    identity = store.accounts.upsert_account('main', None, True)
    client = SongClient()
    first = ('Repeats', ['One', 'Two'])
    repeated = ('Repeats', ['One', 'One', 'Two'])
    if same_export:
        raw = _playlists_zip(first, repeated)
    else:
        initial = import_spotify_library(store, _playlists_zip(first), client, identity, 100)
        assert initial['playlists_imported'] == 1
        raw = _playlists_zip(repeated)

    report = import_spotify_library(store, raw, client, identity, 101)

    assert report['playlists_imported'] == (2 if same_export else 1)
    assert report['playlists_skipped'] == 0
    playlists = store.playlists.get_playlists()
    assert len(playlists) == 2 and not client.created
    expected = [['yt-One', 'yt-One', 'yt-Two'], ['yt-One', 'yt-Two']]
    assert sorted(playlist_videos(store, playlist.id)
                  for playlist in playlists) == expected
    from tests.test_playlist_mirroring import settle_mirror
    for playlist in playlists:
        assert settle_mirror(store.youtube, playlist.id, {identity: client}) == 'confirmed'
    assert sorted([track['videoId'] for track in client._tracks[remote]]
                  for remote, _, _ in client.created) == expected


@pytest.mark.parametrize('same_export', [False, True])
def test_playlist_duplicate_detection_ignores_order_with_equal_song_counts(store, same_export):
    identity = store.accounts.upsert_account('main', None, True)
    client = SongClient()
    first = ('Repeats', ['One', 'One', 'Two'])
    reordered = ('Repeats', ['Two', 'One', 'One'])
    if same_export:
        raw = _playlists_zip(first, reordered)
    else:
        initial = import_spotify_library(store, _playlists_zip(first), client, identity, 100)
        assert initial['playlists_imported'] == 1
        raw = _playlists_zip(reordered)

    report = import_spotify_library(store, raw, client, identity, 101)

    assert report['playlists_imported'] == int(same_export)
    assert report['playlists_skipped'] == 1
    assert report['details']['playlists'][-1]['reason'] == 'already_exists'
    playlist, = store.playlists.get_playlists()
    expected = ['yt-One', 'yt-One', 'yt-Two']
    assert not client.created
    assert playlist_videos(store, playlist.id) == expected
    from tests.test_playlist_mirroring import settle_mirror
    assert settle_mirror(store.youtube, playlist.id, {identity: client}) == 'confirmed'
    assert [track['videoId'] for track in client._tracks[client.created[0][0]]] == expected


def test_same_name_with_different_contents_is_imported(store):
    identity = store.accounts.upsert_account("main", None, True)
    track = store.tracks.upsert_track("existing", "Song", "Artist", "Record", 200)
    playlist = store.playlists.upsert_playlist(identity, "PL_EXISTING", "Road songs", 1, "hash", 1.0)
    store.playlists.set_playlist_tracks(playlist, [track])
    client = LibraryClient()

    client._catalog['existing'] = _track('existing', 'Song', 'Artist', album='Record')

    report = import_spotify_library(store, _account_zip(), client, identity, 1000.0)

    assert report["playlists_imported"] == 1 and report["playlists_skipped"] == 0
    assert not client.created and len(store.playlists.get_playlists()) == 2


def test_deleted_destination_occurrence_does_not_create_a_second_same_named_playlist(store):
    identity = store.accounts.upsert_account('main', None, True)
    song = store.tracks.upsert_track('existing', 'Song', 'Artist', 'Record', 200)
    deleted = store.tracks.upsert_track('deleted', '[Deleted video]', '')
    playlist = store.playlists.upsert_playlist(identity, 'PL_EXISTING', 'Road songs', 2, 'hash', 1)
    store.playlists.set_playlist_tracks(playlist, [song, deleted])
    client = LibraryClient()
    report = import_spotify_library(store, _account_zip(), client, identity, 1000)
    assert report['playlists_failed'] == 1 and report['playlists_imported'] == 0
    assert report['details']['playlists'][0]['reason'] == 'lookup_failed'
    assert client.created == [] and client.added == []
    assert len(store.playlists.get_playlists()) == 1


def test_import_skips_unplayable_catalog_source_and_saves_playable_replacement(store):
    identity = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('gone', 'Song', 'Artist', 'Record', 200, available=True)

    class MissingSource(LibraryClient):
        def get_song(self, video):
            if video == 'gone':
                return {'playabilityStatus': {'status': 'UNPLAYABLE'}}
            return super().get_song(video)

    client = MissingSource()
    report = import_spotify_library(store, _account_zip(), client, identity, 1000)
    assert report['tracks_imported'] == 1
    assert not client.added
    playlist, = store.playlists.get_playlists()
    assert playlist_videos(store, playlist.id) == ['yt1']


def test_spotify_import_can_scan_existing_local_playlist_without_a_mirror(store):
    identity = store.accounts.upsert_account('main', None, True)
    local = store.playlists.create_video_playlist('Local songs', [
        _track('local-only', 'Local song', 'Artist')], account_id=identity)
    client = LibraryClient()

    report = import_spotify_library(store, _account_zip(), client, identity, 1000.0)

    assert report['playlists_imported'] == 1
    assert store.playlists.get_playlist(local).provider_playlist_id is None
    assert [item['primary_video_id'] for item in store.playlists.device_playlist(local)['entries']] == [
        'local-only']


def _playlists_zip(*playlists):
    return _zip({"Playlist1.json": {"playlists": [
        {"name": name, "items": [{"track": {"trackName": title, "artistName": "Artist"}}
                                 for title in titles]} for name, titles in playlists]}})


class SongClient(FakeClient):
    def add_playlist_items(self, playlist_id, videos, *, duplicates=False):
        result = super().add_playlist_items(playlist_id, videos, duplicates=duplicates)
        # A complete YouTube read has a distinct occurrence handle for every
        # saved entry, including repeated songs.
        tracks = self._tracks[playlist_id]
        for index, track in enumerate(tracks):
            if not track.get('setVideoId'):
                tracks[index] = {**track, 'setVideoId': f'{playlist_id}:{index}'}
        return result

    def search(self, query, filter="songs", **options):
        title = query.removesuffix(" Artist")
        track = _track("yt-" + title, title, "Artist")
        self._catalog[track["videoId"]] = track
        return [track]


@pytest.mark.parametrize("discovery", ["visible", "delayed", "unreadable", "duplicate"])
@pytest.mark.parametrize("interruption", ["reply_loss", "local_publication"])
def test_creation_interruption_retains_marker_and_never_recreates_after_restart(
        file_backed_store, monkeypatch, discovery, interruption):
    class LostCreation(SongClient):
        visible = discovery != "delayed"
        readable = discovery != "unreadable"

        def create_playlist(self, title, description):
            remote_id = super().create_playlist(title, description)
            if interruption == "reply_loss":
                raise TimeoutError("creation reply lost")
            return remote_id

        def get_library_playlists(self, limit=None):
            if not self.readable:
                raise ConnectionError("library unavailable")
            rows = [{"playlistId": pid} for pid, _, _ in self.created] if self.visible else []
            return rows + ([{"playlistId": "OTHER"}] if discovery == "duplicate" else [])

        def get_playlist(self, playlistId, limit=None):
            detail = super().get_playlist(playlistId, limit)
            if self.created:
                detail["description"] = self.created[0][2]
            return detail

    store = file_backed_store
    path = store._db_path
    identity = store.accounts.upsert_account("Main", None, True)
    client = LostCreation()
    raw = _playlists_zip(("Road songs", ["One", "Two"]))
    first = import_spotify_library(store, raw, client, identity, 100)
    assert first["playlists_imported"] == 1 and not client.created
    playlist, = store.playlists.get_playlists()
    with monkeypatch.context() as patch:
        if interruption == "local_publication":
            def fail_id_publication(*args):
                raise OSError("interrupted before destination ID publication")

            patch.setattr(store.youtube.repository, "link_mirror", fail_id_publication)
        with pytest.raises(OSError, match='creation reply lost|interrupted before destination'):
            settle_mirror(store.youtube, playlist.id, {identity: client})
    assert playlist.track_count == 2
    assert [entry['primary_video_id'] for entry in store.playlists.device_playlist(playlist.id)['entries']] == [
        'yt-One', 'yt-Two']
    if interruption == 'reply_loss':
        assert not client.added
    store.conn.close()
    store = Store(path)
    try:
        store.init_schema()
        retry = import_spotify_library(store, raw, client, identity, 101)
        assert retry["playlists_skipped"] == 1 and not client.added
        if discovery == 'duplicate':
            with pytest.raises(ValueError, match='More than one'):
                settle_mirror(store.youtube, playlist.id, {identity: client})
            return
        if discovery == 'unreadable':
            with pytest.raises(ConnectionError):
                settle_mirror(store.youtube, playlist.id, {identity: client})
        if discovery == 'delayed':
            assert settle_mirror(store.youtube, playlist.id, {identity: client}) == 'pending_create'
        assert not client.added
        client.visible = client.readable = True
        assert settle_mirror(store.youtube, playlist.id, {identity: client}) == 'confirmed'
        assert store.playlists.get_playlist(playlist.id).track_count == 2
        assert len(client.added) == 1
        assert [t["videoId"] for t in client._tracks["PL_NEW_0"]] == ["yt-One", "yt-Two"]
    finally:
        store.conn.close()
        assert len(client.created) == 1


def test_identical_contents_in_destination_are_skipped_even_in_a_different_order(store):
    identity = store.accounts.upsert_account("main", None, True)
    playlist = store.playlists.upsert_playlist(identity, "PL_EXISTING", "Road songs", 2, "hash", 1)
    ids = [store.tracks.upsert_track(title, title, "Artist", "", 200) for title in ("Two", "One")]
    store.playlists.set_playlist_tracks(playlist, ids)
    client = SongClient()
    report = import_spotify_library(store, _playlists_zip(("Road songs", ["One", "Two"])),
                                    client, identity, 100)
    assert report["details"]["playlists"][0]["reason"] == "already_exists"
    assert client.created == []


def test_existing_playlist_with_corrected_remixer_is_kept(store):
    identity = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.upsert_playlist(identity, 'PL_EXISTING', 'Storm', 2, 'hash', 1)
    title = 'Afterglow (Kasablanca VIP Remix)'
    track = store.tracks.upsert_track('known', title, 'Bob Moses', '', 299)
    store.playlists.set_playlist_tracks(playlist, [track, track])
    source = dict(title='Afterglow (Kasblanca VIP Remix)', artist='Bob Moses', duration_s=298.48,
                  uri='', album='', artists=[{'name': 'Bob Moses'}, {'name': 'Kasablanca'}])
    parsed = {'playlists': [dict(name='Storm', tracks=[source, source])], 'albums': []}
    client = SongClient(catalog={'known': _track('known', title, 'Bob Moses')})
    prepared = prepare_spotify_library(parsed, client, store=store, account_id=identity)
    report = import_spotify_library(store, None, client, identity, 100, prepared=prepared)
    assert report['details']['playlists'][0]['reason'] == 'already_exists'
    assert client.created == client.added == []


def test_incomplete_duplicate_evidence_defers_the_playlist_and_can_retry_without_a_copy(store, monkeypatch):
    from yt_playlist.controllers.recording_matching import RecordingMatcher

    identity = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.upsert_playlist(identity, 'PL_EXISTING', 'Road songs', 1, 'hash', 1)
    track = store.tracks.upsert_track('known', 'Song', 'Artist', '', 200)
    store.playlists.set_playlist_tracks(playlist, [track])
    client = SongClient()
    # Alternate uploads need recording evidence. The identical video ID
    # would already prove that the playlist contains the selected song.
    get_song = client.get_song
    client.get_song = lambda video: ({'playabilityStatus': {'status': 'UNPLAYABLE'}}
                                     if video == 'known' else get_song(video))
    raw = _playlists_zip(('Road songs', ['Song']))
    original = RecordingMatcher.same_playlist
    def unavailable(*args):
        raise TimeoutError('provider unavailable')
    monkeypatch.setattr(RecordingMatcher, 'same_playlist', unavailable)
    report = import_spotify_library(store, raw, client, identity, 100)
    assert report['playlists_failed'] == 1 and report['playlists_imported'] == 0
    assert report['details']['playlists'][0]['reason'] == 'lookup_failed'
    assert client.created == client.added == []
    monkeypatch.setattr(RecordingMatcher, 'same_playlist', original)
    report = import_spotify_library(store, raw, client, identity, 101)
    assert report['details']['playlists'][0]['reason'] == 'already_exists'
    assert client.created == client.added == []


def test_import_fingerprints_are_scoped_to_destination(store):
    first = store.accounts.upsert_account("first", None, True)
    second = store.accounts.upsert_account("second", None, False)
    raw = _playlists_zip(("Road songs", ["Song"]))
    client = SongClient()
    for identity in (first, second):
        report = import_spotify_library(store, raw, client, identity, 100)
        assert report["playlists_imported"] == 1
    assert {p.account_id for p in store.playlists.get_playlists()} == {first, second}


def test_legacy_global_marker_requires_corresponding_destination_contents(store):
    import hashlib
    identity = store.accounts.upsert_account("main", None, True)
    fingerprint = "playlist:" + hashlib.sha256(b"road songs\0song|artist").hexdigest()
    store.settings.set_setting("spotify_library_imported_playlists", json.dumps([fingerprint]))
    raw = _playlists_zip(("Road songs", ["Song"]))
    assert import_spotify_library(store, raw, SongClient(), identity, 100)["playlists_imported"] == 1


def test_lost_batch_response_is_confirmed_by_readback_without_replay(file_backed_store):
    class LostResponse(SongClient):
        fail = True

        def add_playlist_items(self, playlist_id, videos):
            result = super().add_playlist_items(playlist_id, videos)
            if self.fail:
                self.fail = False
                raise RuntimeError("response lost after remote write")
            return result

    store = file_backed_store
    path = store._db_path
    identity = store.accounts.upsert_account("main", None, True)
    client = LostResponse()
    raw = _playlists_zip(("Road songs", ["One", "Two"]))
    first = import_spotify_library(store, raw, client, identity, 100)
    assert first["playlists_imported"] == 1 and not client.created
    playlist, = store.playlists.get_playlists()
    with pytest.raises(RuntimeError, match='response lost'):
        settle_mirror(store.youtube, playlist.id, {identity: client})
    assert store.playlists.get_playlists()[0].track_count == 2
    store.conn.close()
    store = Store(path)
    try:
        store.init_schema()
        recovered = import_spotify_library(store, raw, client, identity, 101)
        assert recovered["playlists_skipped"] == 1
        assert settle_mirror(store.youtube, playlist.id, {identity: client}) == 'confirmed'
        assert len(client.created) == len(client.added) == 1
        report = import_spotify_library(store, raw, client, identity, 102)
        assert report["playlists_skipped"] == 1 and report["tracks_imported"] == 0
        assert report["details"]["playlists"][0]["reason"] == "previously_imported"
        assert len(client.created) == len(client.added) == 1
        assert store.playlists.get_playlists()[0].track_count == 2
        assert [t["videoId"] for t in client._tracks[client.created[0][0]]] == ["yt-One", "yt-Two"]
    finally:
        store.conn.close()


def test_background_mirror_wakes_wait_for_the_local_spotify_batch(store, monkeypatch):
    account = store.accounts.upsert_account('Main', None, True)
    client = SongClient()
    outcomes = []

    def on_save(identity):
        outcomes.append(store.youtube.reconcile_mirror(identity, {account: client}, defer_uncertain=True))

    monkeypatch.setattr(store.playlists, 'wake', on_save)
    raw = _playlists_zip(('First', ['One', 'One']), ('Second', ['Two']))
    report = import_spotify_library(store, raw, client, account, 100)
    assert outcomes[:2] == ['pending_transfer', 'pending_transfer']
    assert report['tracks_imported'] == 3
    assert [row['tracks_added'] for row in report['details']['playlists']] == [2, 1]
    assert not client.created
    for playlist in store.playlists.get_playlists():
        assert settle_mirror(store.youtube, playlist.id, {account: client}) == 'confirmed'
    assert len(client.created) == 2
    again = import_spotify_library(store, raw, client, account, 101)
    assert again['tracks_imported'] == 0 and again['playlists_skipped'] == 2


def test_large_import_saves_full_local_order_before_bounded_remote_batches(store):
    iid = store.accounts.upsert_account('Main', None, True)
    titles = [f'Song {i:03}' for i in range(250)]
    raw = _playlists_zip(('Large', titles))
    class ObservingClient(SongClient):
        def create_playlist(self, title, description):
            saved, = store.playlists.get_playlists()
            assert saved.title == title and saved.track_count == 250
            assert [entry['primary_video_id'] for entry in store.playlists.device_playlist(saved.id)['entries']] == [
                'yt-' + song for song in titles]
            return super().create_playlist(title, description)

    client = ObservingClient()
    report = import_spotify_library(store, raw, client, iid, 100)
    assert report['playlists_imported'] == 1 and report['tracks_imported'] == 250
    playlist, = store.playlists.get_playlists()
    assert not client.created
    assert settle_mirror(store.youtube, playlist.id, {iid: client}) == 'confirmed'
    assert [len(batch) for _, batch in client.added] == [100, 100, 50]
    assert playlist.track_count == 250
    assert playlist_videos(store, playlist.id) == [
        'yt-' + song for song in titles]


def test_failed_second_batch_keeps_complete_local_order_and_resumes_same_mirror(store):
    iid = store.accounts.upsert_account('Main', None, True)
    titles = [f'Song {i:03}' for i in range(250)]
    raw = _playlists_zip(('Large', titles))
    class FailedSecondBatch(SongClient):
        fail = True

        def add_playlist_items(self, playlist_id, videos, *, duplicates=False):
            if self.fail and len(self.added) == 1:
                self.fail = False
                raise TimeoutError('second batch did not complete')
            return super().add_playlist_items(playlist_id, videos, duplicates=duplicates)

    client = FailedSecondBatch()
    first = import_spotify_library(store, raw, client, iid, 100)
    assert first['playlists_imported'] == 1 and not client.created
    assert first['tracks_imported'] == first['details']['playlists'][0]['tracks_added'] == 250
    assert first['details']['playlists'][0]['tracks_unmatched'] == 0
    assert first['details']['unmatched_tracks'] == []
    playlist, = store.playlists.get_playlists()
    assert playlist.track_count == 250
    assert len(store.playlists.get_playlist_track_ids(playlist.id)) == 250
    assert len(store.rec_evidence.eligible_keys()) == 250
    with pytest.raises(TimeoutError, match='second batch'):
        settle_mirror(store.youtube, playlist.id, {iid: client})
    assert [item['videoId'] for item in client._tracks['PL_NEW_0']] == [
        'yt-' + title for title in titles[:100]]
    still_pending = import_spotify_library(store, raw, client, iid, 150)
    assert still_pending['tracks_imported'] == still_pending['details']['playlists'][0]['tracks_added'] == 0
    assert still_pending['details']['playlists'][0]['tracks_unmatched'] == 0
    assert settle_mirror(store.youtube, playlist.id, {iid: client}) == 'confirmed'
    report = import_spotify_library(store, raw, client, iid, 200)
    assert report['playlists_skipped'] == 1
    assert report['tracks_imported'] == 0
    assert len(client.created) == 1
    assert store.playlists.get_playlist(playlist.id).track_count == 250
    assert [item['videoId'] for item in client._tracks['PL_NEW_0']] == [
        'yt-' + title for title in titles]


@pytest.mark.parametrize('missing', [False, True])
def test_prior_destination_requires_confirmed_absence_before_replacement(store, monkeypatch, missing):
    from yt_playlist.controllers.spotify_library_parse import playlist_fingerprint
    from yt_playlist.util.retry import with_retry

    monkeypatch.setitem(with_retry.__kwdefaults__, 'sleep', lambda _: None)
    account = store.accounts.upsert_account('Main', None, True)
    raw = _playlists_zip(('Road songs', ['One', 'Two']))
    key = playlist_fingerprint(load_spotify_library(raw)['playlists'][0])
    client = SongClient()
    previous = client.create_playlist('Road songs', 'old marker')
    store.settings.save_spotify_transfer(account, key, {
        'ytm_playlist_id': previous, 'marker': 'old marker', 'complete': False,
        'order_verified': False, 'last_run_added': 0, 'updated_at': 90})
    original = client.get_playlist

    def read(pid, limit=None):
        if pid != previous:
            return original(pid, limit=limit)
        if missing:
            error = RuntimeError('gone')
            error.code = 404
            raise error
        return {'title': 'Road songs'}

    client.get_playlist = read
    first = import_spotify_library(store, raw, client, account, 100)
    assert first['playlists_imported'] == 1 and first['tracks_imported'] == 2
    playlist, = store.playlists.get_playlists()
    assert playlist_videos(store, playlist.id) == ['yt-One', 'yt-Two']
    if missing:
        assert settle_mirror(store.youtube, playlist.id, {account: client}) == 'pending_remote'
        client.deleted.append(previous)
        assert settle_mirror(store.youtube, playlist.id, {account: client}) == 'remote_removed'
    else:
        with pytest.raises(ValueError, match='complete playlist'):
            settle_mirror(store.youtube, playlist.id, {account: client})
        client.get_playlist = original
    assert len(client.created) == 1
    second = import_spotify_library(store, raw, client, account, 101)
    assert second['playlists_skipped'] == 1
    assert second['tracks_imported'] == 0
    playlist, = store.playlists.get_playlists()
    assert settle_mirror(store.youtube, playlist.id, {account: client}) == 'confirmed'
    assert len(client.created) == 1 + int(missing)
    saved = store.settings.spotify_transfer_receipts(account)[key]
    assert (store.youtube.mirror_state(playlist.id)['provider_playlist_id'] != previous) == missing
    assert saved['source_video_ids'] == ['yt-One', 'yt-Two']


@pytest.mark.parametrize('published_prefix,known_id', [(False, True), (True, True), (False, False)])
def test_prior_provider_first_import_keeps_remote_and_local_identity(store, published_prefix, known_id):
    from yt_playlist.controllers.spotify_library_parse import _fingerprint, _song_key
    from yt_playlist.util.matching import normalize

    identity = store.accounts.upsert_account('Main', None, True)
    client = SongClient()
    raw = _playlists_zip(('Road songs', ['One', 'Two']))
    for title in ('One', 'Two'):
        client.search(f'{title} Artist')
    remote = client.create_playlist('Road songs', 'old import marker')
    client.add_playlist_items(remote, ['yt-One'])
    previous = None
    if published_prefix:
        track = store.tracks.upsert_track('yt-One', 'One', 'Artist', '', 200)
        previous = store.playlists.publish_playlist_snapshot(
            identity, remote, 'Road songs', [track], 90,
            expected_revision=store.playlists.playlist_revision(identity, remote),
            remote_items=[{'video_id': 'yt-One', 'handle': f'{remote}:0'}])
    fingerprint = _fingerprint('playlist', normalize('Road songs'),
                               *(str(_song_key(title, 'Artist')) for title in ('One', 'Two')))
    store.settings.save_spotify_transfer(identity, fingerprint, {
        'source_video_ids': ['yt-One', 'unavailable-upload'], 'ytm_playlist_id': remote if known_id else None,
        'marker': 'old import marker', 'complete': False, 'order_verified': False,
        'last_run_added': 1, 'updated_at': 90})

    report = import_spotify_library(store, raw, client, identity, 100)

    assert report['playlists_imported'] == 1
    assert report['tracks_imported'] == (1 if published_prefix else 2)
    playlist, = store.playlists.get_playlists()
    assert previous is None or playlist.id == previous
    assert client.added == [(remote, ['yt-One'])]
    assert store.settings.spotify_transfer_receipts(identity)[fingerprint]['source_video_ids'] == ['yt-One', 'yt-Two']
    assert settle_mirror(store.youtube, playlist.id, {identity: client}) == 'confirmed'
    assert store.youtube.mirror_state(playlist.id)['provider_playlist_id'] == remote
    assert [item['primary_video_id'] for item in store.playlists.device_playlist(playlist.id)['entries']] == [
        'yt-One', 'yt-Two']
    assert [item['videoId'] for item in client._tracks[remote]] == ['yt-One', 'yt-Two']
    assert len(client.created) == 1


def test_one_failed_playlist_does_not_stop_the_others(store):
    class FailingClient(SongClient):
        def create_playlist(self, title, description):
            if title == "Broken":
                raise RuntimeError("create rejected")
            return super().create_playlist(title, description)

    identity = store.accounts.upsert_account("main", None, True)
    client = FailingClient()
    report = import_spotify_library(store, _playlists_zip(("Broken", ["One"]), ("Good", ["Two"])),
                                    client, identity, 100)
    assert report["playlists_failed"] == 0 and report["playlists_imported"] == 2
    assert not client.created
    playlists = {p.title: p.id for p in store.playlists.get_playlists()}
    with pytest.raises(RuntimeError, match='create rejected'):
        settle_mirror(store.youtube, playlists['Broken'], {identity: client})
    assert settle_mirror(store.youtube, playlists['Good'], {identity: client}) == 'confirmed'
    assert client.created[0][1] == "Good"
    # Both confirmed local selections remain Library evidence while the first
    # playlist's provider mirror needs a retry.
    assert len(store.rec_evidence.eligible_keys()) == 2


def test_different_recordings_remain_ambiguous_and_are_never_substituted(store):
    class AmbiguousClient(SongClient):
        def search(self, query, filter="songs", **options):
            return [_track("studio", "Song", "Artist", dur=200),
                    _track("alternate", "Song", "Artist", dur=320)]

    identity = store.accounts.upsert_account("main", None, True)
    raw = _playlists_zip(("Road songs", ["Song"]))
    client = AmbiguousClient()
    prepared = prepare_spotify_library(load_spotify_library(raw), client)
    assert prepared["playlists"][0]["resolution"][0]["status"] == "ambiguous"
    assert client.created == client.added == []
    report = import_spotify_library(store, None, client, identity, 100, prepared=prepared)
    assert report["tracks_unmatched"] == 1 and report["playlists_skipped"] == 1
    assert client.created == []


@pytest.mark.parametrize("result", [
    _track("other-artist", "A very long song title that could hide the wrong artist", "Other"),
    _track("live", "Song (Live)", "Artist"),
])
def test_matching_preserves_artist_and_recording_version(result):
    source_title = "Song" if result["videoId"] == "live" else result["title"]
    client = FakeClient(search_results=[result])
    prepared = prepare_spotify_library({"playlists": [{"name": "Source", "tracks": [
        {"title": source_title, "artist": "Artist", "album": "", "uri": ""}]}], "albums": []}, client)
    assert prepared["playlists"][0]["resolution"][0]["status"] == "unmatched"


def test_unavailable_and_duplicate_search_results_are_classified():
    raw = _playlists_zip(("Source", ["Song"]))
    song = _track("yt", "Song", "Artist")
    for results, expected in (([song, song], "matched"), ([{**song, "isAvailable": False}], "unavailable")):
        prepared = prepare_spotify_library(load_spotify_library(raw), FakeClient(search_results=results))
        assert prepared["playlists"][0]["resolution"][0]["status"] == expected


def test_studio_and_live_rows_have_independent_lookups_and_import_markers(store):
    identity = store.accounts.upsert_account("main", None, True)
    client = SongClient()
    raw = _playlists_zip(("Source", ["Song", "Song (Live)"]))
    prepared = prepare_spotify_library(load_spotify_library(raw), client)
    rows = prepared["playlists"][0]["resolution"]
    assert [row["match"]["videoId"] for row in rows] == ["yt-Song", "yt-Song (Live)"]
    first = import_spotify_library(store, _playlists_zip(("Source", ["Song"])), client, identity, 100)
    assert first["playlists_imported"] == 1
    live = import_spotify_library(store, _playlists_zip(("Source", ["Song (Live)"])), client, identity, 101)
    assert live["playlists_imported"] == 1
    assert len(store.playlists.get_playlists()) == 2 and not client.created


def test_failed_lookup_can_be_recovered_in_the_same_playlist(store, monkeypatch):
    monkeypatch.setattr("yt_playlist.controllers.spotify_library.with_retry", lambda operation: operation())

    class LookupFailure(SongClient):
        fail = True

        def search(self, query, filter="songs", **options):
            if self.fail and 'Two' in query:
                raise RuntimeError("lookup failed")
            return super().search(query, filter)

    identity = store.accounts.upsert_account("main", None, True)
    raw = _playlists_zip(("Source", ["One", "Two"]))
    client = LookupFailure()
    first = import_spotify_library(store, raw, client, identity, 100)
    assert first["playlists_failed"] == 1 and first["tracks_imported"] == 1
    client.fail = False
    again = import_spotify_library(store, raw, client, identity, 101)
    assert again["playlists_imported"] == 1 and again["tracks_imported"] == 1
    playlist, = store.playlists.get_playlists()
    assert settle_mirror(store.youtube, playlist.id, {identity: client}) == 'confirmed'
    assert len(client.created) == 1
    assert len(client._tracks[client.created[0][0]]) == 2


def test_later_import_match_does_not_restore_a_song_the_user_removed(store, monkeypatch):
    monkeypatch.setattr("yt_playlist.controllers.spotify_library.with_retry", lambda operation: operation())

    class LookupFailure(SongClient):
        fail = True

        def search(self, query, filter="songs", **options):
            if self.fail and 'Two' in query:
                raise RuntimeError('lookup pending')
            return super().search(query, filter)

    identity = store.accounts.upsert_account('main', None, True)
    client = LookupFailure()
    raw = _playlists_zip(('Source', ['One', 'Two']))
    assert import_spotify_library(store, raw, client, identity, 100)['playlists_failed'] == 1
    playlist, = store.playlists.get_playlists()
    saved = store.playlists.device_playlist(playlist.id)
    store.playlists.edit_device_playlist(playlist.id, saved['content_hash'], 'remove',
                                         occurrence=saved['entries'][0]['id'])

    client.fail = False
    assert import_spotify_library(store, raw, client, identity, 101)['playlists_imported'] == 1
    assert [entry['primary_video_id'] for entry in store.playlists.device_playlist(playlist.id)['entries']] == [
        'yt-Two']
    from tests.test_playlist_mirroring import settle_mirror
    assert settle_mirror(store.youtube, playlist.id, {identity: client}) == 'confirmed'
    assert [track['videoId'] for track in client._tracks[client.created[0][0]]] == ['yt-Two']
    saved = store.playlists.device_playlist(playlist.id)
    store.playlists.edit_device_playlist(playlist.id, saved['content_hash'], 'undo')
    assert [entry['primary_video_id'] for entry in store.playlists.device_playlist(playlist.id)['entries']] == [
        'yt-One', 'yt-Two']


def test_album_failure_preserves_playlist_results_and_later_albums(store):
    class AlbumFailure(LibraryClient):
        def __init__(self):
            super().__init__()
            self.failed = False

        def rate_playlist(self, playlist_id, rating):
            if not self.failed:
                self.failed = True
                raise RuntimeError("save rejected")
            super().rate_playlist(playlist_id, rating)

    identity = store.accounts.upsert_account("main", None, True)
    client = AlbumFailure()
    first = import_spotify_library(store, _account_zip(), client, identity, 100)
    assert first["playlists_imported"] == 1
    assert first["albums_unmatched"] == 2
    assert first["details"]["albums"][0]["reason"] == "lookup_or_save_failed"
    again = import_spotify_library(store, _account_zip(), client, identity, 101)
    assert again["playlists_imported"] == again["albums_imported"] == 1
    assert again['tracks_imported'] == 0 and again['tracks_unmatched'] == 1
    assert len(store.playlists.get_playlists()) == 1 and not client.created


def test_album_match_treats_expanded_edition_as_the_same_release():
    class EditionClient(LibraryClient):
        def search(self, query, filter="songs", **options):
            if filter == "albums":
                return [{"browseId": "MPRE_FAT", "title": "The Fat of the Land - Expanded Edition",
                         "artists": [{"name": "The Prodigy"}]}]
            return []

    candidates = find_album_candidates(
        EditionClient(), {"title": "The Fat of the Land", "artist": "The Prodigy"})

    assert candidates[0]["browse_id"] == "MPRE_FAT"
    assert candidates[0]["title_score"] == 1.0
    assert candidates[0]["artist_score"] == 1.0
    assert candidates[0]["confident"] is True


def test_second_spotify_edition_is_skipped_after_equivalent_album_is_saved(store):
    payload = _zip({"Spotify Account Data/YourLibrary.json": {"albums": [
        {"artist": "The Prodigy", "album": "The Fat of the Land - Expanded Edition",
         "uri": "spotify:album:expanded"},
        {"artist": "The Prodigy", "album": "The Fat of the Land",
         "uri": "spotify:album:original"},
    ]}})

    class EditionClient(LibraryClient):
        def __init__(self):
            super().__init__()
            self._albums["MPRE_FAT"] = {
                "title": "The Fat of the Land - Expanded Edition",
                "artists": [{"name": "The Prodigy"}], "audioPlaylistId": "OLAK_FAT",
                "type": "Album", "thumbnails": []}

        def search(self, query, filter="songs", **options):
            if filter == "albums":
                return [{"browseId": "MPRE_FAT", "title": "The Fat of the Land - Expanded Edition",
                         "artists": [{"name": "The Prodigy"}]}]
            return []

    identity = store.accounts.upsert_account("main", None, True)
    report = import_spotify_library(store, payload, EditionClient(), identity, 1000.0)

    assert report["albums_imported"] == 1
    assert report["albums_skipped"] == 1
    assert report["albums_unmatched"] == 0
    assert report["details"]["albums"][1]["reason"] == "already_in_library"


def test_spotify_import_skips_repeat_before_extension_readback(store, monkeypatch):
    identity = store.accounts.upsert_account('main', None, True)
    client = SongClient()
    dispatched = []
    monkeypatch.setattr(client, 'ensure_playlist_items',
                        lambda pid, reqs, *, exact=False: dispatched.append((pid, [r['videoId'] for r in reqs])))
    raw = _playlists_zip(('Async mix', ['One', 'Two']))

    report = import_spotify_library(store, raw, client, identity, 100)
    assert report['playlists_imported'] == 1
    assert report['playlists_failed'] == 0
    assert report['tracks_imported'] == 2
    assert not dispatched and not client.created
    playlist, = store.playlists.get_playlists()
    assert store.youtube.reconcile_mirror(playlist.id, {identity: client}) == 'pending_update'
    playlist, = store.playlists.get_playlists()
    assert playlist.provider_playlist_id
    assert dispatched == [(playlist.provider_playlist_id, ['yt-One', 'yt-Two'])]
    assert client._tracks[playlist.provider_playlist_id] == []

    settled = import_spotify_library(store, raw, client, identity, 101)
    assert settled['playlists_skipped'] == 1 and len(dispatched) == 1
    client.add_playlist_items(playlist.provider_playlist_id, ['yt-One', 'yt-Two'])
    assert settle_mirror(store.youtube, playlist.id, {identity: client}) == 'confirmed'
    again = import_spotify_library(store, raw, client, identity, 102)
    assert again['playlists_skipped'] == 1
    assert again['playlists_imported'] == 0
    assert again['playlists_failed'] == 0
    assert len(client.created) == 1
