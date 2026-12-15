"""Song actions save locally, mirror through the right account, and preserve metadata."""
from yt_playlist.core import sqlite as sqlite3

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from tests.conftest import FakeClient, _track
from tests.store_fixture_support import bounded_consumer_schema, uncontended_file_consumer_store as store
from tests.metadata_provenance_support import metadata_provenance
from tests.test_playlist_mirroring import MirrorClient, settle_mirror
from yt_playlist.web import app as webapp
from yt_playlist.web.app import create_app
from yt_playlist.web.routes import app_update, playlists as playlist_routes, songs as song_routes


pytestmark = pytest.mark.usefixtures('native_sql_calls')


@pytest.fixture(scope='module')
def _pristine_current_schema():
    # Song actions consume catalog identities and metadata, independently of
    # the shipped vocabulary and snapshot admission machinery.
    with bounded_consumer_schema((('electronic', 'Electronic'), ('art-pop', 'Art Pop'),
                                  ('jazz', 'Jazz'), ('ambient', 'Ambient')),
                                 snapshot_guards=False) as schema:
        yield schema


SONG = {"video_id": "new-song", "title": "A song's <title>", "artist": "Artist & Friends",
        "album": "New Album", "album_browse": "MPRE_new", "duration": "3:45",
        "thumbnail": "https://example.com/song.jpg"}


def seed_song_actions(store):
    main_id = store.accounts.upsert_account("Main", None, True)
    other_id = store.accounts.upsert_account("Other account", None, False)
    offline_id = store.accounts.upsert_account("Offline", None, False)
    source = store.playlists.upsert_playlist(main_id, "SOURCE", "Source mix", 1, "h", 1)
    destination = store.playlists.upsert_playlist(other_id, "DEST", "Evening mix", 0, "", 1)
    system = store.playlists.upsert_playlist(main_id, "LM", "Liked Music", 0, "", 1)
    offline = store.playlists.upsert_playlist(offline_id, "OFFLINE", "Offline mix", 0, "", 1)
    track = store.tracks.upsert_track("owned-song", "Owned Song", "Artist & Friends", "Album", 180)
    store.playlists.set_playlist_tracks(source, [track])
    main = FakeClient(catalog={SONG['video_id']: _track(SONG['video_id'], SONG['title'], SONG['artist'], 225)},
                      albums={"MPRE_new": {
        "title": "New Album", "artists": [{"name": "Artist & Friends"}],
        "tracks": [{"videoId": SONG["video_id"], "title": SONG["title"], "duration": "3:45"}],
    }})
    other = FakeClient()
    clients = {main_id: main, other_id: other}
    app = create_app(store, lambda: clients, now_fn=lambda: 100.0, background_work=False)
    return {"app": app, "main": main, "other": other, "main_id": main_id,
            "source": source, "destination": destination, "system": system, "offline": offline,
            "clients": clients, "store": store}


@pytest.fixture
def songs(store, monkeypatch):
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [song_routes.build(ctx),
                                                        playlist_routes.build(ctx), app_update.build(ctx)])
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())
    monkeypatch.setattr(webapp, 'preload_home_templates', lambda _env: None)
    data = seed_song_actions(store)
    with TestClient(data["app"], base_url="http://127.0.0.1") as client:
        yield {**data, "http": client}


def test_destinations_include_offline_playlists_exclude_system_and_mark_duplicates(songs):
    data = songs["http"].get("/songs/playlists", params={"video_id": "owned-song"}).json()
    assert data == {"multiple_identities": True, "playlists": [
        {"id": songs["destination"], "title": "Evening mix", "identity": "Other account", "already_present": False},
        {"id": songs["offline"], "title": "Offline mix", "identity": "Offline", "already_present": False},
        {"id": songs["source"], "title": "Source mix", "identity": "Main", "already_present": True},
    ]}


@pytest.mark.parametrize('operation', ['create', 'add'])
@pytest.mark.parametrize('identity', ['catalog', 'recording'])
def test_song_playlist_save_adds_the_selected_recording_to_library(songs, operation, identity):
    store = songs['store']
    store.tracks.observe_track_entry('cached-other', 'Another song', 'Another artist')
    song = dict(SONG)
    if identity == 'recording':
        store.tracks.observe_track_entry(SONG['video_id'], SONG['title'], SONG['artist'])
        song = {'recording_id': store.tracks.recording_for_source(SONG['video_id']),
                'title': SONG['title']}
    assert not store.tracks.library_identity_key_for_video(SONG['video_id'])
    if operation == 'create':
        response = songs['http'].post('/songs/create-playlist', json={'name': 'Chosen songs', 'song': song})
    else:
        response = songs['http'].post('/songs/add-to-playlist',
            json={'playlist_id': songs['destination'], 'song': song})
    assert response.status_code == 200
    assert store.tracks.library_identity_key_for_video(SONG['video_id'])
    result = store.search.omni_search(SONG['title'])
    assert [row['video_id'] for section in result['sections'] if section['kind'] == 'songs'
            for row in section['rows']] == [SONG['video_id']]
    assert not store.tracks.library_identity_key_for_video('cached-other')
    assert not songs['main'].created and not songs['main'].added
    assert not songs['other'].created and not songs['other'].added


def test_create_saves_an_ordinary_playlist_before_mirroring_on_main_account(songs):
    response = songs["http"].post("/songs/create-playlist", json={"name": "  Soul favorites  ", "song": SONG})
    assert response.status_code == 200
    data = response.json()
    assert data["message"] == "Playlist created."
    assert data["added"] is True
    playlist = songs["store"].playlists.get_playlist(int(data["url"].split("/")[-1]))
    assert playlist.title == "Soul favorites" and playlist.account_id == songs["main_id"]
    assert playlist.created_at == 100.0
    assert playlist.thumbnail == SONG["thumbnail"]
    assert next(p for p in songs["store"].playlists.get_playlists() if p.id == playlist.id).thumbnail == SONG["thumbnail"]
    tracks = songs["store"].charts.playlist_tracks_detail(playlist.id)
    assert [(t["video_id"], t["duration"], t["album_browse"]) for t in tracks] == [(SONG["video_id"], 225, "MPRE_new")]
    assert playlist.provider_playlist_id not in songs["store"].playlists.get_playlist_groups()
    assert not songs["main"].created and not songs["main"].added
    assert not songs["other"].created and not songs["other"].added
    main, other = MirrorClient(), MirrorClient()
    other_id = songs["store"].playlists.get_playlist(songs["destination"]).account_id
    assert settle_mirror(songs["store"].youtube, playlist.id, {
        songs["main_id"]: main, other_id: other}) == 'confirmed'
    mirrored = songs["store"].playlists.get_playlist(playlist.id)
    assert [t['videoId'] for t in main.playlists[mirrored.provider_playlist_id]['tracks']] == [SONG['video_id']]
    assert main.creations == 1 and other.creations == 0


@pytest.mark.parametrize('cover', [None, 'https://example.com/playlist.jpg'])
def test_add_uses_destination_account_and_preserves_existing_order(songs, cover):
    http, store, destination = songs["http"], songs["store"], songs["destination"]
    store.playlists.upsert_playlist(store.playlists.get_playlist(destination).account_id,
                                   'DEST', 'Evening mix', 0, '', 1, thumbnail=cover)
    store.playlists.set_playlist_tracks(destination, store.playlists.get_playlist_track_ids(songs["source"]))
    main, other = MirrorClient(), MirrorClient()
    other.playlists['DEST'] = {'title': 'Evening mix', 'description': '', 'tracks': []}
    clients = {songs['main_id']: main, store.playlists.get_playlist(destination).account_id: other}
    assert settle_mirror(store.youtube, destination, clients) == 'confirmed'
    writes = other.writes
    response = http.post("/songs/add-to-playlist", json={"playlist_id": destination, "song": SONG})
    assert response.status_code == 200 and response.json()["message"] == "Song added."
    assert not songs["other"].added and not songs["main"].added
    assert other.writes == writes
    assert [t["video_id"] for t in store.charts.playlist_tracks_detail(destination)] == ["owned-song", SONG["video_id"]]
    assert store.playlists.get_playlist(destination).track_count == 2
    assert store.playlists.get_playlist(destination).thumbnail == (cover or SONG["thumbnail"])
    again = http.post("/songs/add-to-playlist", json={"playlist_id": destination, "song": SONG})
    assert "already" in again.json()["message"]
    assert settle_mirror(store.youtube, destination, clients) == 'confirmed'
    assert [t['videoId'] for t in other.playlists['DEST']['tracks']] == ['owned-song', SONG['video_id']]
    assert other.writes == writes + 1
    assert main.creations == main.writes == 0
    assert settle_mirror(store.youtube, destination, clients) == 'confirmed'
    assert other.writes == writes + 1


@pytest.mark.parametrize("target", ["system", "missing"])
def test_invalid_destination_does_not_write(songs, target):
    response = songs["http"].post("/songs/add-to-playlist", json={
        "playlist_id": songs.get(target, 999999), "song": SONG})
    assert response.status_code == 422
    assert not songs["main"].added and not songs["other"].added


@pytest.mark.parametrize("body", [
    {"name": " ", "song": SONG}, {"name": "Mix", "song": {**SONG, "video_id": ""}},
    {"name": "Mix", "song": {**SONG, "video_id": "two ids"}},
])
def test_invalid_create_does_not_write(songs, body):
    assert songs["http"].post("/songs/create-playlist", json=body).status_code == 422
    assert not songs["main"].created


def test_disconnected_main_creates_locally_and_mirrors_when_its_account_returns(songs):
    songs["clients"].pop(songs["main_id"])
    response = songs["http"].post("/songs/create-playlist", json={"name": "Mix", "song": SONG})
    assert response.status_code == 200 and response.json()['added'] is True
    assert not songs["main"].created and not songs["other"].created
    store = songs['store']
    pid = int(response.json()['url'].rsplit('/', 1)[1])
    assert [t['video_id'] for t in store.charts.playlist_tracks_detail(pid)] == [SONG['video_id']]
    assert store.youtube.reconcile_mirror(pid, songs['clients']) == 'waiting_for_account'
    assert store.youtube.playback_plan(pid)['kind'] == 'local'
    main, other = MirrorClient(), MirrorClient()
    other_id = store.playlists.get_playlist(songs['destination']).account_id
    assert settle_mirror(store.youtube, pid, {songs['main_id']: main, other_id: other}) == 'confirmed'
    assert main.creations == 1 and other.creations == 0
    assert [t['videoId'] for t in main.playlists['PL_MIRROR_1']['tracks']] == [SONG['video_id']]


def test_offline_destination_accepts_song_before_its_account_returns(songs):
    store, pid = songs['store'], songs['offline']
    response = songs['http'].post('/songs/add-to-playlist', json={'playlist_id': pid, 'song': SONG})
    assert response.status_code == 200 and response.json()['message'] == 'Song added.'
    assert [t['video_id'] for t in store.charts.playlist_tracks_detail(pid)] == [SONG['video_id']]
    assert store.youtube.reconcile_mirror(pid, songs['clients']) == 'waiting_for_account'
    assert not songs['main'].added and not songs['other'].added
    offline = MirrorClient()
    offline.playlists['OFFLINE'] = {'title': 'Offline mix', 'description': '', 'tracks': []}
    assert settle_mirror(store.youtube, pid, {
        store.playlists.get_playlist(pid).account_id: offline}) == 'confirmed'
    assert [t['videoId'] for t in offline.playlists['OFFLINE']['tracks']] == [SONG['video_id']]
    assert offline.creations == 0


def test_remote_create_failure_preserves_local_playlist_and_recovers_without_duplicate(songs):
    store, mirror = songs['store'], MirrorClient()
    mirror.fail_after_create = True
    response = songs["http"].post("/songs/create-playlist", json={"name": "Mix", "song": SONG})
    assert response.status_code == 200 and response.json()['added'] is True
    pid = int(response.json()['url'].rsplit('/', 1)[1])
    clients = {songs['main_id']: mirror}
    with pytest.raises(OSError, match='create acknowledgement lost'):
        store.youtube.reconcile_mirror(pid, clients)
    assert store.playlists.get_playlist(pid).title == 'Mix'
    assert [t['video_id'] for t in store.charts.playlist_tracks_detail(pid)] == [SONG['video_id']]
    assert store.youtube.playback_plan(pid)['kind'] == 'local'
    assert settle_mirror(store.youtube, pid, clients) == 'confirmed'
    assert mirror.creations == 1
    assert [t['videoId'] for t in mirror.playlists['PL_MIRROR_1']['tracks']] == [SONG['video_id']]


@pytest.mark.parametrize('unknown', [False, True])
def test_new_song_playlist_survives_incomplete_first_page_and_lost_add_reply(songs, monkeypatch, unknown):
    from tests.core.test_playlist_page_accounting import first
    from tests.test_saved_album_snapshot import _production_client
    from yt_playlist.controllers.youtube import playlists
    from yt_playlist.integrations.youtube_music_errors import LibrarySnapshotError
    from yt_playlist.util.retry import with_retry

    # Representative of the reported first-page shape: a message inside the playlist shelf,
    # a continuation, and no verifiable zero-count header. Use the production reader/parser.
    response = first([{'messageRenderer': {}}])
    columns = response['contents']['twoColumnBrowseResultsRenderer']
    header = columns['tabs'][0]['tabRenderer']['content']['sectionListRenderer']['contents'][0]
    del header['musicResponsiveHeaderRenderer']['secondSubtitle']
    columns['secondaryContents']['sectionListRenderer']['contents'][0]['musicPlaylistShelfRenderer'][
        'continuations'] = [{'nextContinuationData': {'continuation': 'not-ready'}}]
    reader, bridge = _production_client([response] * 3)
    monkeypatch.setattr(playlists, 'with_retry', lambda fn: with_retry(fn, sleep=lambda _: None))
    client, store = MirrorClient(), songs['store']
    readable = client.get_playlist
    monkeypatch.setattr(client, 'get_playlist', reader.get_playlist)
    result = songs['http'].post('/songs/create-playlist', json={'name': 'Mix', 'song': SONG})
    assert result.status_code == 200
    data = result.json()
    assert data['added'] is True and not bridge.calls
    playlist = store.playlists.get_playlist(int(data['url'].rsplit('/', 1)[1]))
    assert playlist.track_count == 1
    clients = {songs['main_id']: client}
    with pytest.raises(LibrarySnapshotError, match='incomplete'):
        store.youtube.reconcile_mirror(playlist.id, clients)
    assert bridge.calls and client.creations == 1 and client.writes == 0
    assert store.playlists.get_playlist(playlist.id).provider_playlist_id == 'PL_MIRROR_1'
    assert [t['video_id'] for t in store.charts.playlist_tracks_detail(playlist.id)] == [SONG['video_id']]
    assert store.youtube.playback_plan(playlist.id)['kind'] == 'local'
    monkeypatch.setattr(client, 'get_playlist', readable)
    client.fail_after_add = unknown
    assert settle_mirror(store.youtube, playlist.id, clients) == 'confirmed'
    writes = client.writes
    assert settle_mirror(store.youtube, playlist.id, clients) == 'confirmed'
    assert client.creations == 1 and client.writes == writes == 1
    assert [t['videoId'] for t in client.playlists['PL_MIRROR_1']['tracks']] == [SONG['video_id']]


def test_failed_local_creation_cannot_create_remote_playlist_or_report_success(songs, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError('Local materialization failed')

    before = songs['store'].playlists.get_playlists()
    monkeypatch.setattr(songs['store'].playlists, 'create_device_playlist', fail)
    response = songs['http'].post('/songs/create-playlist', json={'name': 'Mix', 'song': SONG})
    assert response.status_code == 502
    assert songs['store'].playlists.get_playlists() == before
    assert not songs['main'].created and not songs['main'].added
    assert not songs['other'].created and not songs['other'].added


@pytest.mark.parametrize('unknown', [False, True])
def test_song_creation_and_add_keep_local_order_through_rejected_or_lost_remote_add(songs, monkeypatch, unknown):
    from copy import deepcopy
    from types import SimpleNamespace
    from yt_playlist.controllers.youtube import playlists

    clock = [100.0]
    monkeypatch.setattr(playlists, 'time', SimpleNamespace(time=lambda: clock[0]))
    store, main, other = songs['store'], MirrorClient(), MirrorClient()
    other.playlists['DEST'] = {'title': 'Evening mix', 'description': '', 'tracks': []}
    clients = {songs['main_id']: main, store.playlists.get_playlist(songs['destination']).account_id: other}
    store.playlists.set_playlist_tracks(songs['destination'],
        store.playlists.get_playlist_track_ids(songs['source']))
    assert settle_mirror(store.youtube, songs['destination'], clients) == 'confirmed'
    response = songs["http"].post("/songs/create-playlist", json={"name": "Mix", "song": SONG})
    assert response.status_code == 200
    data = response.json()
    assert data['added'] is True and data['message'] == 'Playlist created.'
    playlist = store.playlists.get_playlist(int(data['url'].rsplit('/', 1)[1]))
    assert playlist.title == 'Mix' and playlist.track_count == 1
    assert playlist.thumbnail == SONG['thumbnail']
    response = songs["http"].post("/songs/add-to-playlist", json={"playlist_id": songs["destination"], "song": SONG})
    assert response.status_code == 200 and response.json()['message'] == 'Song added.'
    for pid, mirror in ((playlist.id, main), (songs['destination'], other)):
        expected = ([SONG['video_id']] if pid == playlist.id else ['owned-song', SONG['video_id']])
        add, read = mirror.add_playlist_items, mirror.get_playlist
        attempts, unseen = [], {}
        started = clock[0]

        def fail(identity, videos, **options):
            attempts.append((identity, list(videos)))
            if unknown:
                unseen[identity] = read(identity)
                add(identity, videos, **options)
                # The fixture extension owns provider transport failures;
                # the backend receives no execution acknowledgement.
                raise OSError('Song response lost after commit')
            return {'status': 'STATUS_FAILED'}

        def readback(identity, **options):
            if identity in unseen and clock[0] - started < playlists.MIRROR_READBACK_WAIT_S:
                return deepcopy(unseen[identity])
            return read(identity, **options)

        with monkeypatch.context() as patch:
            patch.setattr(mirror, 'get_playlist', readback)
            patch.setattr(mirror, 'add_playlist_items', fail)
            assert store.youtube.reconcile_mirror(pid, clients) == 'pending_update'
            remote_id = store.playlists.get_playlist(pid).provider_playlist_id
            assert attempts == [(remote_id, [SONG['video_id']])]
            assert [t['video_id'] for t in store.charts.playlist_tracks_detail(pid)] == expected
            assert store.youtube.playback_plan(pid)['kind'] == 'local'
            assert [t['videoId'] for t in mirror.playlists[remote_id]['tracks']] == (
                expected if unknown else expected[:-1])
            patch.setattr(mirror, 'add_playlist_items', add)
            writes = mirror.writes
            assert store.youtube.reconcile_mirror(pid, clients) == 'pending_update'
            assert mirror.writes == writes
            clock[0] += playlists.MIRROR_READBACK_WAIT_S
            assert settle_mirror(store.youtube, pid, clients) == 'confirmed'
            assert mirror.writes == writes + int(not unknown)
        remote_id = store.playlists.get_playlist(pid).provider_playlist_id
        assert [t['videoId'] for t in mirror.playlists[remote_id]['tracks']] == expected
        writes = mirror.writes
        assert settle_mirror(store.youtube, pid, clients) == 'confirmed'
        assert mirror.writes == writes
    assert main.creations == 1 and other.creations == 0


@pytest.mark.parametrize('manual_genre', [None, 'Jazz'])
def test_metadata_loads_current_values_originals_and_genre_sources(songs, manual_genre):
    import time
    from yt_playlist.providers.enrichment_attempts import TrackSink

    store = songs['store']
    tid = store.playlists.get_playlist_track_ids(songs['source'])[0]
    store.tracks.set_track_title(tid, 'Corrected title')
    track = store.tracks.track_for_waterfall(tid)
    providers = ('musicbrainz', 'discogs', 'lastfm')
    sink = TrackSink(store, track, providers)
    now = time.time()
    for provider, fields in (
            ('musicbrainz', {'genre': 'Electronic', 'year': '1995'}),
            ('discogs', {'genre': 'Art Pop'}),
            ('lastfm', {'genre': None})):
        sink.capture_result('metadata-options', provider, fields, now)
        for field, value in fields.items():
            sink.log('metadata-options', provider, field, value)
        sink.apply_fields(provider, fields)
        store.enrichment_state.record_enrichment_attempt(
            track['identity_key'], provider, fields, video_id=track['video_id'],
            providers=providers, run_id='metadata-options', now=now,
            delivery_id=sink.result_delivery(provider))
    if manual_genre:
        store.tracks.set_track_genre(tid, manual_genre)
    response = songs['http'].get('/songs/metadata', params={'video_id': 'owned-song'})
    assert response.status_code == 200
    data = response.json()
    artist_id = store.artists.track_credits(tid)[0]['artist_id']
    assert data['metadata'] == {
        'track_id': tid, 'title': 'Corrected title', 'artist': 'Artist & Friends',
        'genre': manual_genre or 'Electronic', 'year': '1995',
        'orig_title': 'Owned Song', 'orig_artist': 'Artist & Friends',
        'artist_links': [{'name': 'Artist & Friends', 'artist_id': artist_id,
                          'href': f'/artist?artist_id={artist_id}'}],
    }
    assert sorted(data['genre_options'], key=lambda option: option['value']) == [
        {'value': 'Art Pop', 'providers': ['discogs']},
        {'value': 'Electronic', 'providers': ['musicbrainz']},
    ]


def test_metadata_saves_all_fields_and_restores_originals(songs, monkeypatch):
    from unittest.mock import Mock

    store = songs['store']
    tid = store.playlists.get_playlist_track_ids(songs['source'])[0]
    store.playlists.set_playlist_tracks(songs['destination'], [tid])
    update = Mock()
    monkeypatch.setattr(songs['app'].state.ctx.rec_worker, '_schedule', update)
    body = {'song': {'video_id': 'owned-song', 'title': 'Stale display', 'artist': 'Stale artist'},
            'title': ' Fixed title ', 'artist': ' Fixed artist ', 'genre': ' Art Pop ', 'year': ' 1998 '}
    assert songs['http'].post('/songs/metadata', json=body).status_code == 200
    for pid in (songs['source'], songs['destination']):
        track = store.charts.playlist_tracks_detail(pid)[0]
        assert (track['title'], track['artist'], track['genre'], track['year']) == (
            'Fixed title', 'Fixed artist', 'Art Pop', '1998')
    update.assert_not_called()  # Metadata is consumed by scheduled grooming.
    body.update(title='Owned Song', artist='Artist & Friends', genre='', year='')

    def authorizer(action, name, *_):
        if action == sqlite3.SQLITE_READ and name in {'sqlite_schema', 'sqlite_master'}:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    store.conn.set_authorizer(authorizer)
    try:
        assert songs['http'].post('/songs/metadata', json=body).status_code == 200
    finally:
        store.conn.set_authorizer(None)
    track = store.charts.playlist_tracks_detail(songs['source'])[0]
    assert track['title'] == 'Owned Song' and track['artist'] == 'Artist & Friends'
    assert not track['genre'] and not track['year']
    assert not track['title_edited'] and not track['artist_edited']


def _provider_metadata(store, source_id, provider, fields):
    """Finish a provider result and select its genre, as the waterfall does."""
    import time
    from yt_playlist.providers.enrichment_attempts import TrackSink

    track = store.tracks.track_for_waterfall(source_id)
    providers, now = (provider,), time.time()
    sink = TrackSink(store, track, providers)
    sink.capture_result('song-metadata', provider, fields, now)
    for field, value in fields.items():
        sink.log('song-metadata', provider, field, value)
    sink.apply_fields(provider, fields)
    store.enrichment_state.record_enrichment_attempt(
        track['identity_key'], provider, fields, video_id=track['video_id'],
        providers=providers, run_id='song-metadata', now=now,
        delivery_id=sink.result_delivery(provider))
    recording = store.tracks.catalog_subject(source_id)['recording_id']
    store.enrichment.refresh_genre(recording, {provider: fields['genre']}, providers, now=now)


def test_metadata_save_preserves_unchanged_provider_selection(songs):
    store = songs['store']
    tid = store.playlists.get_playlist_track_ids(songs['source'])[0]
    _provider_metadata(store, tid, 'discogs', {'genre': 'Electronic', 'year': '1995'})
    before = metadata_provenance(store, tid)['fields']
    assert before['genre']['value'] == 'Electronic' and before['genre']['source'] == 'discogs'
    assert before['mb_year']['value'] == '1995' and before['mb_year']['source'] == 'discogs'
    body = {'song': {'video_id': 'owned-song', 'title': 'Owned Song'},
            'title': 'Fixed title', 'artist': 'Artist & Friends', 'genre': 'Electronic', 'year': '1995'}
    assert songs['http'].post('/songs/metadata', json=body).status_code == 200
    fields = metadata_provenance(store, tid)['fields']
    assert fields['genre']['source'] == fields['mb_year']['source'] == 'discogs'
    assert not fields['genre']['override'] and not fields['mb_year']['override']


def test_metadata_partial_save_preserves_background_enrichment(songs):
    store = songs['store']
    tid = store.playlists.get_playlist_track_ids(songs['source'])[0]
    _provider_metadata(store, tid, 'discogs', {'genre': 'Ambient', 'year': '2022'})
    before = store.tracks.metadata_for_video('owned-song')
    assert before['genre'] == 'Ambient' and before['year'] == '2022'
    provenance = metadata_provenance(store, tid)['fields']
    assert provenance['genre']['source'] == provenance['mb_year']['source'] == 'discogs'
    body = {'song': {'video_id': 'owned-song', 'title': 'Owned Song'}, 'title': 'Fixed title'}
    assert songs['http'].post('/songs/metadata', json=body).status_code == 200
    track = store.tracks.metadata_for_video('owned-song')
    assert track['title'] == 'Fixed title' and track['genre'] == 'Ambient' and track['year'] == '2022'
    fields = metadata_provenance(store, tid)['fields']
    assert fields['genre'] == provenance['genre'] and fields['mb_year'] == provenance['mb_year']


def test_editing_uncached_song_does_not_acquire_library_membership(songs):
    http, store = songs['http'], songs['store']
    before = store.rec_query.library_keys()
    assert http.get('/songs/metadata', params={'video_id': SONG['video_id']}).json()['metadata'] is None
    body = {'song': SONG, 'title': 'Corrected title', 'artist': SONG['artist'], 'genre': 'Jazz', 'year': '2020'}
    assert http.post('/songs/metadata', json=body).status_code == 200
    track = store.tracks.metadata_for_video(SONG['video_id'])
    assert track['title'] == 'Corrected title' and track['orig_title'] == SONG['title']
    assert track['genre'] == 'Jazz' and track['year'] == '2020'
    assert store.rec_query.library_keys() == before
    assert not store.tracks.song_library_membership(SONG['video_id'])['owned']
    assert not songs['main'].added and not songs['other'].added


@pytest.mark.parametrize('change', [{'title': '  '}, {'year': 'last year'}, {'year': '95'}, {'genre': 'x' * 81}])
def test_invalid_metadata_does_not_partially_save(songs, change):
    before = songs['store'].tracks.metadata_for_video('owned-song')
    body = {'song': {'video_id': 'owned-song', 'title': 'Owned Song'},
            'title': 'Updated', 'artist': 'Updated', 'genre': 'Jazz', 'year': '2000', **change}
    assert songs['http'].post('/songs/metadata', json=body).status_code == 422
    assert songs['store'].tracks.metadata_for_video('owned-song') == before


@pytest.mark.parametrize('video_id', ['owned-song', 'uncached-song'])
def test_metadata_write_failure_rolls_back_fields_and_retry_completes(songs, monkeypatch, video_id):
    before = songs['store'].tracks.metadata_for_video(video_id)
    repository = songs['store'].metadata_choices.repository
    store_choice = repository.store
    written = []

    def fail_year(inputs, field, value, *args, **kwargs):
        if field == 'mb_year':
            raise RuntimeError('write failed')
        result = store_choice(inputs, field, value, *args, **kwargs)
        written.append(field)
        return result

    monkeypatch.setattr(repository, 'store', fail_year)
    body = {'song': {'video_id': video_id, 'title': 'Original', 'artist': 'Original artist'},
            'title': 'Updated', 'artist': 'Updated artist', 'genre': 'Jazz', 'year': '2000'}
    with pytest.raises(RuntimeError, match='write failed'):
        songs['http'].post('/songs/metadata', json=body)
    assert {'title', 'artist', 'genre'} <= set(written)
    failed = songs['store'].tracks.metadata_for_video(video_id)
    if before is not None:
        assert failed == before
    else:
        # Catalog observation is independently committed and does not join the
        # metadata repository's write unit or acquire library membership.
        assert failed['title'] == 'Original' and failed['artist'] == 'Original artist'
        assert not failed['genre'] and not failed['year']
        assert not songs['store'].tracks.song_library_membership(video_id)['owned']
    monkeypatch.setattr(repository, 'store', store_choice)
    assert songs['http'].post('/songs/metadata', json=body).status_code == 200
    saved = songs['store'].tracks.metadata_for_video(video_id)
    assert (saved['title'], saved['artist'], saved['genre'], saved['year']) == (
        'Updated', 'Updated artist', 'Jazz', '2000')
