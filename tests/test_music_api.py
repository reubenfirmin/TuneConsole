"""Local client contracts use real catalog scopes and the normal player."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from yt_playlist.controllers.music_api import MusicAPI
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.music_api_contract import AppendMusicPlaylist, CreateMusicPlaylist, PlayMusic, SearchMusic, StartRadio, TrackSelection
from yt_playlist.mcp_server import create_server
from yt_playlist.repos.music_api import MusicAPIRepo
from yt_playlist.web.app import create_app
from yt_playlist.web.music_player import MusicPlayer


@pytest.fixture
def music_api(store):
    return MusicAPI(MusicAPIRepo(store), profiles=store.musical_profiles, tracks=store.tracks,
        playlists=store.playlists.repository, music=SimpleNamespace(catalog={'tracks': {}, 'copies': {}, 'albums': {}}))


def song(store, video, *, saved=True, **fields):
    source = store.tracks.upsert_track(video, fields.pop('title', video), 'Artist', 'Album',
                                       fields.pop('duration_s', 200), library=saved, **fields)
    if saved:
        account = store.accounts.upsert_account('main', None, True)
        pid = store.playlists.upsert_playlist(account, 'PLlibrary', 'Library', 1, 'hash', 0.)
        store.playlists.set_playlist_tracks(pid, [*store.playlists.get_playlist_track_ids(pid), source])
    recording = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (source,)).fetchone()[0]
    return recording, source


def test_structured_search_scopes_precede_metrics_and_missing_is_not_zero(store, music_api):
    a, _ = song(store, 'dub')
    missing, _ = song(store, 'unknown')
    outside, _ = song(store, 'outside', saved=False)
    store.conn.execute('UPDATE recordings SET bpm=95 WHERE id IN (?,?)', (a, outside))
    store.conn.commit()
    result = music_api.search(SearchMusic(metrics={'bpm': {'minimum': 80, 'maximum': 110}}))
    assert [r['track_id'] for r in result['results']] == [a]
    all_rows = music_api.search(SearchMusic(sort='bpm', descending=True))['results']
    assert [r['track_id'] for r in all_rows] == [a, missing]
    assert all_rows[1]['metrics']['bpm'] is None


def test_search_pagination_and_literal_text(store, music_api):
    for video in ('100%', 'beta', 'gamma'):
        song(store, video)
    result = music_api.search(SearchMusic(limit=2))
    assert result['total'] == 3 and result['next_offset'] == 2
    page = music_api.search(SearchMusic(limit=2, offset=2))
    assert len(page['results']) == 1 and page['next_offset'] is None
    assert [r['title'] for r in music_api.search(SearchMusic(query='100%'))['results']] == ['100%']
    with pytest.raises(ValueError, match='Unknown metrics'):
        music_api.search(SearchMusic(metrics={'bpm);DROP TABLE recordings;--': {'minimum': 1}}))


def test_metadata_explicit_missing_values_and_unavailable_source(store, music_api):
    recording, source = song(store, 'song')
    metadata = music_api.metadata(recording).model_dump()
    assert metadata['contract_version'] == 'tuneconsole.track.v1'
    assert metadata['track_id'] == recording
    assert metadata['vibes']['relax']['value'] is None
    assert metadata['audio_attributes']['bpm']['value'] is None
    assert metadata['audio_attributes']['loudness']['unit'] == 'essentia.average_loudness'
    assert metadata['musical_character'] is None
    assert metadata['playback_sources'][0]['source_id'] == source
    store.tracks.upsert_track('song', 'song', 'Artist', available=False)
    with pytest.raises(ValueError, match='unavailable'):
        music_api.queue(PlayMusic(kind='track', id=recording, source_id=source))


def test_metadata_listens_keep_every_timestamp_and_actual_audible_duration(store, music_api):
    from uuid import uuid4
    from yt_playlist.repos.history import HistoryRepo

    _, local_id, recording, local_source, _ = local_album_track(store, music_api, 'Song', 'Album')
    other, _ = song(store, 'unrelated')
    account = store.accounts.upsert_account('listens', None, False)
    with store.conn as conn:
        conn.execute("UPDATE track_sources SET library_origin='local_music' WHERE id=?", (local_source,))
        conn.executemany('INSERT INTO play_events(account_id,recording_id,played_at) VALUES (?,?,?)',
                         [(account, recording, at) for at in range(200)])
        conn.execute('INSERT INTO play_events(account_id,recording_id,played_at) VALUES (?,?,?)',
                     (account, other, 202))
        key = conn.execute('SELECT identity_key FROM recordings WHERE id=?', (recording,)).fetchone()[0]
        conn.execute('INSERT INTO play_events(account_id,unresolved_subject_key,played_at) VALUES (?,?,?)',
                     (account, key, 201))
    assert HistoryRepo(store).record_local_listen(local_id, str(uuid4()), str(uuid4()), 12.5, False, True,
                                                 199, 'UTC')
    data = music_api.metadata(recording)
    expected = [{'timestamp': at, 'duration_seconds': None} for at in range(200)]
    expected += [{'timestamp': 199, 'duration_seconds': 12.5}, {'timestamp': 201, 'duration_seconds': None}]
    assert data.listening['events'] == expected
    assert data.duration_seconds == 200


def test_metadata_reports_reused_selected_pool_once_without_ppr_or_old_surfaces(store, music_api):
    recording, _ = song(store, 'song')
    with store.conn as conn:
        generations = [conn.execute('''INSERT INTO recommendation_generations
            (external_key,output_digest,input_revision,created_at) VALUES (?,?,0,1)''',
            (f'g-{i}', str(i) * 64)).lastrowid for i in range(2)]
        pools = []
        for i, purpose in enumerate(('card', 'ppr', 'card')):
            pool = conn.execute('''INSERT INTO recommendation_pools
                (pool_key,input_fingerprint,content_digest,purpose,eligible_count)
                VALUES (?,?,?,?,1)''', (f'pool-{i}', 'a' * 64, str(i) * 64, purpose)).lastrowid
            conn.execute('INSERT INTO recommendation_candidates(pool_id,recording_id,rank,score) VALUES (?,?,0,?)',
                         (pool, recording, None if purpose == 'ppr' else .7))
            conn.execute('UPDATE recommendation_pools SET complete=1 WHERE id=?', (pool,))
            pools.append(pool)
        for generation, selections in ((generations[0], [pools[0], pools[0], pools[1]]),
                                       (generations[1], [pools[2]])):
            conn.execute('''INSERT INTO recommendation_generation_surfaces
                (generation_id,surface,pool_count,output_count) VALUES (?,'home',?,0)''',
                (generation, len(selections)))
            for mode, pool in enumerate(selections):
                conn.execute('''INSERT INTO recommendation_surface_pools
                    (generation_id,surface,mode_key,purpose,pool_id) VALUES (?,'home',?,'card',?)''',
                    (generation, str(mode), pool))
            conn.execute("UPDATE recommendation_generations SET status='ready' WHERE id=?", (generation,))
            conn.execute("UPDATE recommendation_generations SET status='published',published_at=2 WHERE id=?", (generation,))
        conn.execute('UPDATE recommendation_generation_surfaces SET selected=1 WHERE generation_id=?',
                     (generations[0],))
    result = music_api.metadata(recording).personalized_predictions
    assert len(result) == 1
    assert result[0]['pool_key'] == 'pool-0' and result[0]['score'] == .7


def test_create_device_playlist_preserves_order_without_implicit_source_pins(store, music_api):
    a, sa = song(store, 'first')
    b, sb = song(store, 'second')
    result = music_api.create_playlist(CreateMusicPlaylist(name='Ordered', tracks=[
        {'track_id': b, 'source_id': sb}, {'track_id': a, 'source_id': sa}]))
    assert result['status'] == 'confirmed'
    saved = store.playlists.repository.device_playlist(result['playlist_id'])
    assert [r['recording_id'] for r in saved['entries']] == [b, a]
    assert all(row['source_pin_id'] is None for row in saved['entries'])
    assert all(row['playback_source_policy'] is None for row in saved['entries'])
    queue = music_api.queue(PlayMusic(kind='playlist', id=result['playlist_id']))
    assert [r['videoId'] for r in queue] == ['second', 'first']
    assert all('sourcePolicy' not in entry for entry in queue)
    results = music_api.search(SearchMusic(kind='playlists', query='Ordered'))
    assert results['results'][0]['id'] == result['playlist_id']


def test_reusing_selection_facts_preserves_version_exclusions_and_write_revision(store, music_api):
    original, source = song(store, 'original')
    cover, _ = song(store, 'cover')
    other, _ = song(store, 'other')
    playlist = store.playlists.create_device_playlist('Radio', [(source, original, None)])
    before = store.playlists.device_playlist(playlist)
    previous = store.tracks.version_policy()
    store.tracks.edit_recording_relationships(
        'cover', 'link', now=20, kind='cover_of', other_video='original')

    with pytest.raises(ActionInputError) as stale:
        music_api.add_recording(playlist, TrackSelection(track_id=other), version_policy=previous)
    assert stale.value.code == 'version_preview_changed'
    assert store.playlists.device_playlist(playlist) == before

    current = store.tracks.version_policy()
    with pytest.raises(ActionInputError) as conflict:
        music_api.add_recording(playlist, TrackSelection(track_id=cover), version_policy=current)
    assert conflict.value.code == 'version_conflict'
    assert store.playlists.device_playlist(playlist) == before
    assert music_api.add_recording(playlist, TrackSelection(track_id=other), version_policy=current)['added']


def test_create_device_playlist_keeps_deliberate_repeat(store, music_api):
    recording, source = song(store, 'repeat')
    result = music_api.create_playlist(CreateMusicPlaylist(name='Repeat', tracks=[
        {'track_id': recording, 'source_id': source},
        {'track_id': recording, 'source_id': source},
    ]))

    assert result['status'] == 'confirmed'
    saved = store.playlists.repository.device_playlist(result['playlist_id'])
    assert [entry['recording_id'] for entry in saved['entries']] == [recording, recording]
    assert len({entry['id'] for entry in saved['entries']}) == 2


def test_create_playlist_keeps_deliberate_repeat_after_version_grouping(store, music_api):
    recording, source = song(store, 'repeat')
    song(store, 'other-version', title='repeat (live)')
    store.tracks.edit_recording_relationships(
        'repeat', 'link', now=20, kind='version_group', other_video='other-version')
    assert store.tracks.version_policy()['confirmed_memberships']

    result = music_api.create_playlist(CreateMusicPlaylist(name='Repeat', tracks=[
        {'track_id': recording, 'source_id': source},
        {'track_id': recording, 'source_id': source},
    ]))

    assert result['status'] == 'confirmed'
    saved = store.playlists.repository.device_playlist(result['playlist_id'])
    assert [entry['recording_id'] for entry in saved['entries']] == [recording, recording]


def test_create_playlist_keeps_explicitly_selected_versions_in_order(store, music_api):
    original, original_source = song(store, 'original', title='Song')
    live, live_source = song(store, 'live', title='Song (live)')
    store.tracks.edit_recording_relationships(
        'original', 'link', now=20, kind='version_group', other_video='live')
    assert store.tracks.version_policy()['confirmed_memberships']

    result = music_api.create_playlist(CreateMusicPlaylist(name='Selected performances', tracks=[
        {'track_id': live, 'source_id': live_source},
        {'track_id': original, 'source_id': original_source},
        {'track_id': live, 'source_id': live_source},
    ]))

    assert result['status'] == 'confirmed'
    saved = store.playlists.repository.device_playlist(result['playlist_id'])
    assert [entry['recording_id'] for entry in saved['entries']] == [live, original, live]
    assert len({entry['id'] for entry in saved['entries']}) == 3
    queue = music_api.queue(PlayMusic(kind='playlist', id=result['playlist_id']))
    assert [entry['videoId'] for entry in queue] == ['live', 'original', 'live']


def test_rejected_playlist_does_not_write_a_destination(store, music_api):
    a, source = song(store, 'one')
    result = music_api.create_playlist(CreateMusicPlaylist(name='Invalid', tracks=[
        {'track_id': a, 'source_id': source}, {'track_id': a, 'source_id': 99999}]))
    assert result['status'] == 'rejected'
    assert result['rejected'][0]['position'] == 1
    assert not store.playlists.repository.list_device_playlists()


def test_append_preserves_existing_occurrences_order_repeats_and_undo(store, music_api):
    a, _ = song(store, 'first')
    b, source = song(store, 'next')
    pid = music_api.create_playlist(CreateMusicPlaylist(name='Existing', tracks=[{'track_id': a}]))['playlist_id']
    before = store.playlists.device_playlist(pid)

    result = music_api.append_playlist(AppendMusicPlaylist(playlist_id=pid, tracks=[
        {'track_id': b, 'source_id': source}, {'track_id': a}, {'track_id': b}]))

    assert result == {'status': 'confirmed', 'playlist_id': pid, 'href': f'/playlist/{pid}',
                      'added': 3, 'rejected': []}
    after = store.playlists.device_playlist(pid)
    assert [row['recording_id'] for row in after['entries']] == [a, b, a, b]
    assert after['entries'][0]['id'] == before['entries'][0]['id']
    assert all(row['source_pin_id'] is None for row in after['entries'])
    assert store.playlists.edit_device_playlist(pid, after['content_hash'], 'undo')
    assert store.playlists.device_playlist(pid)['entries'] == before['entries']


def test_append_rejects_all_before_writing_and_reports_missing_playlist(store, music_api):
    a, _ = song(store, 'first')
    b, _ = song(store, 'next')
    pid = music_api.create_playlist(CreateMusicPlaylist(name='Existing', tracks=[{'track_id': a}]))['playlist_id']
    before = store.playlists.device_playlist(pid)
    result = music_api.append_playlist(AppendMusicPlaylist(playlist_id=pid, tracks=[
        {'track_id': b}, {'track_id': b, 'source_id': 999999}]))
    assert result['status'] == 'rejected' and result['added'] == 0
    assert result['rejected'][0]['position'] == 1
    assert store.playlists.device_playlist(pid) == before
    with pytest.raises(ValueError, match='Playlist not found'):
        music_api.append_playlist(AppendMusicPlaylist(playlist_id=999999, tracks=[{'track_id': b}]))


def test_playlist_context_is_retained_when_resolving_each_saved_occurrence(store, music_api):
    recording, _ = song(store, 'first')
    pid = music_api.create_playlist(CreateMusicPlaylist(name='Chilled Trio', tracks=[{'track_id': recording}]))['playlist_id']
    entry, = music_api.queue(PlayMusic(kind='playlist', id=pid))
    expected = {'kind': 'playlist', 'title': 'Chilled Trio', 'url': f'/playlist/{pid}'}
    assert entry['playbackContext'] == expected
    assert music_api.playlist_source(pid, entry['occurrenceId'])['playbackContext'] == expected


def test_radio_contract_accepts_one_seed_or_the_normal_automatic_choice():
    assert StartRadio().model_dump() == {'track_id': None, 'playlist_id': None}
    assert StartRadio(track_id=1).track_id == 1
    assert StartRadio(playlist_id=2).playlist_id == 2
    with pytest.raises(ValueError, match='not both'):
        StartRadio(track_id=1, playlist_id=2)


def test_radio_without_a_player_does_not_create_a_session(store):
    recording, _ = song(store, 'first')
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        before = store.playlists.repository.list_device_playlists()
        result = client.post('/api/music/radio/start', json={'track_id': recording}).json()
        assert result == {'status': 'unavailable', 'reason': 'no_app_player'}
        assert store.playlists.repository.list_device_playlists() == before


def test_album_play_publishes_the_fetched_tracklist_before_resolving_recordings(store):
    from tests.conftest import FakeClient
    from yt_playlist.repos import album_catalog

    account = store.accounts.upsert_account('Main', None, True)
    with store.conn:
        album_id = album_catalog.observe(store.conn, 'MPRE_new', title='New album', artist='Artist')
    album = {'title': 'New album', 'artists': [{'name': 'Artist'}], 'tracks': [
        {'videoId': 'first', 'title': 'First', 'duration': '3:01'},
        {'videoId': 'second', 'title': 'Second', 'duration': '2:40'}]}

    class Catalog(FakeClient):
        def get_album(self, browse):
            assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
            return super().get_album(browse)

    remote = Catalog(albums={'MPRE_new': album})
    app = create_app(store, lambda: {account: remote}, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1') as client, ThreadPoolExecutor() as requests:
        with client.websocket_connect('/api/music/player', headers={'host': '127.0.0.1'}) as player:
            response = requests.submit(client.post, '/api/music/play', json={'kind': 'album', 'id': album_id})
            command = player.receive_json()
            entries = command['entries']
            assert [entry['videoId'] for entry in entries] == ['first', 'second']
            assert [entry['recordingId'] for entry in entries] == [
                store.tracks.recording_for_source(video) for video in ('first', 'second')]
            assert all(type(entry['recordingId']) is int for entry in entries)
            assert store.collection.has_published_album_tracklist('MPRE_new')
            assert not store.collection.saved_album_ids()
            player.send_json({'id': command['id'], 'status': 'dispatched'})
            assert response.result(5).json()['status'] == 'dispatched'


@pytest.mark.parametrize('status', ['playing', 'dispatched'])
def test_player_confirms_only_the_matching_client_and_request(status):
    async def run():
        player = MusicPlayer()
        assert (await player.play([]))['status'] == 'unavailable'
        class Socket:
            async def send_json(self, command):
                self.command = command
        socket = Socket()
        player.connect(socket)
        task = asyncio.create_task(player.play([{'source': 'youtube', 'videoId': 'one'}]))
        await asyncio.sleep(0)
        player.acknowledge(object(), socket.command['id'], {'status': status})
        assert not task.done()
        player.acknowledge(socket, socket.command['id'], {'status': status})
        assert await task == {'status': status}
        task = asyncio.create_task(player.play([{}]))
        await asyncio.sleep(0)
        player.disconnect(socket)
        assert (await task)['status'] == 'unconfirmed'
    asyncio.run(run())


def test_mcp_workflow_through_real_app_routes(store):
    pytest.importorskip('mcp')
    from mcp import Client
    a, _ = song(store, 'first')
    b, _ = song(store, 'second')
    app = create_app(store, lambda: {}, background_work=False)
    server = create_server(transport=httpx.ASGITransport(app=app))

    async def run():
        async with Client(server, raise_exceptions=True) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert tools['search_music'].annotations.read_only_hint
            assert not tools['create_playlist'].annotations.read_only_hint
            assert not tools['append_to_playlist'].annotations.read_only_hint
            assert not tools['start_radio'].annotations.read_only_hint
            result = await client.call_tool('search_music', {'filters': {'artist': 'Artist'}})
            assert len(result.structured_content['results']) == 2, result
            result = await client.call_tool('get_track_metadata', {'track_id': a})
            assert result.structured_content['track_id'] == a
            result = await client.call_tool('create_playlist', {'playlist': {
                'name': 'MCP selection', 'tracks': [{'track_id': b}, {'track_id': a}]}})
            pid = result.structured_content['playlist_id']
            appended = await client.call_tool('append_to_playlist', {'playlist': {
                'playlist_id': pid, 'tracks': [{'track_id': b}]}})
            assert appended.structured_content['status'] == 'confirmed'
            result = await client.call_tool('play_music', {'selection': {'kind': 'playlist', 'id': pid}})
            assert result.structured_content['status'] == 'unavailable'
            assert [r['recording_id'] for r in store.playlists.repository.device_playlist(pid)['entries']] == [b, a, b]
    asyncio.run(run())


def test_api_rejects_foreign_hosts_and_websocket_origins(store):
    app = create_app(store, lambda: {}, background_work=False)
    with TestClient(app, base_url='http://evil.example') as client:
        assert client.get('/api/music/capabilities').status_code == 400
    with TestClient(app, base_url='http://127.0.0.1') as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect('/api/music/player', headers={'origin': 'https://evil.example'}):
                pytest.fail('Foreign origin was accepted')


@pytest.mark.parametrize('url', ['http://example.com', 'http://localhost@evil.example',
                               'http://127.0.0.1/path', 'file:///tmp/socket'])
def test_companion_only_connects_to_loopback(url):
    with pytest.raises(ValueError, match='loopback'):
        create_server(url)


def test_measured_estimated_and_missing_vibes_follow_the_shared_population(store, music_api, monkeypatch):
    from tests.audio_model_support import save_measured_vibe
    measured, _ = song(store, 'measured')
    estimated, _ = song(store, 'estimated')
    outside, _ = song(store, 'outside', saved=False)
    discovery, _ = song(store, 'discovery', saved=False)
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (discovery,)).fetchone()[0]
    store.discovery.upsert_discovered_track(key, 'discovery', 'discovery', 'Artist', None, None, None, None, None, 1)
    with store.conn:
        save_measured_vibe(store.conn, measured, 'relax', .4)
        save_measured_vibe(store.conn, outside, 'relax', 1.)
        save_measured_vibe(store.conn, discovery, 'relax', .8)
        pid = store.conn.execute("INSERT INTO predictions(recording_id,vibe,score,support,kind,lineage_complete) "
            "VALUES (?,'relax',.3,.5,'artist',0)", (estimated,)).lastrowid
        store.conn.execute("INSERT INTO recording_vibes(recording_id,vibe,score,support,source,prediction_id) "
            "VALUES (?,'relax',.3,.5,'artist',?)", (estimated, pid))
    filters = {'metrics': {'vibe.relax': {'minimum': 0}}, 'sort': 'vibe.relax', 'descending': True}
    assert [r['track_id'] for r in music_api.search(SearchMusic(**filters))['results']] == [measured, estimated]
    assert [r['track_id'] for r in music_api.search(SearchMusic(scope='library_discovery', **filters))['results']] == [discovery, measured, estimated]
    direct = music_api.metadata(measured).vibes['relax']
    prediction = music_api.metadata(estimated).vibes['relax']
    assert (direct.kind, direct.model_version, direct.value) == ('measurement', None, .4)
    assert (prediction.kind, prediction.model_version, prediction.value) == ('estimate', None, .3)
    assert prediction.support == .5 and prediction.provenance['prediction_id'] == pid
    pytest.importorskip('mcp')
    from mcp import Client
    server = create_server(transport=httpx.ASGITransport(app=create_app(store, lambda: {}, background_work=False)))
    async def check_contract():
        async with Client(server, raise_exceptions=True) as client:
            for identity, kind in ((measured, 'measurement'), (estimated, 'estimate')):
                result = (await client.call_tool('get_track_metadata', {'track_id': identity})).structured_content
                assert result['vibes']['relax']['kind'] == kind
                assert result['vibes']['relax']['value'] is not None
    asyncio.run(check_contract())


def test_album_search_and_playback_require_the_complete_order(store, music_api):
    a, sa = song(store, 'one')
    b, sb = song(store, 'two')
    store.collection.cache_album_tracklist('release', 'Ordered album', 'Artist', '2001', [], entries=[
        {'entry_id': sb, 'position': 0}, {'entry_id': sa, 'position': 1}])
    album = store.collection.album_id('release')
    result = music_api.search(SearchMusic(kind='albums', query='Ordered'))['results']
    assert result[0]['id'] == album and result[0]['href'] == '/album?browse=release'
    queue = music_api.queue(PlayMusic(kind='album', id=album))
    assert [r['videoId'] for r in queue] == ['two', 'one']
    assert {r['albumId'] for r in queue} == {album}


def local_album_track(store, music_api, title, album, *, saved=True):
    from yt_playlist.repos import local_sources, track_sources, worker_settings

    recording, remote = song(store, title, saved=saved)
    identity = 'local-' + uuid5(NAMESPACE_URL, title).hex
    with store.conn:
        source = track_sources.create(store.conn, recording, None, None, title, 'Artist',
            local={'local_id': identity, 'local_root': '/controlled', 'local_path': '/controlled/' + identity + '.wav',
                   'local_revision': '[1,2,3,4]', 'local_details': json.dumps({
                       'title': title, 'artist': 'Artist', 'album': album, 'tagged': True}), 'local_present': 1})
        store.conn.execute('UPDATE track_sources SET mb_year=?,available=1 WHERE id=?', ('2001', source))
    store.tracks.set_track_genre(remote, 'Dub')
    entry = {'source': 'local', 'localId': identity, 'title': title, 'artist': 'Artist', 'album': album,
             'mediaUrl': '/local-audio/' + identity, 'available': True, 'thumbnail': None}
    music_api.music.catalog['tracks'][identity] = {**entry, 'entry': entry}
    aid = 'local-' + uuid5(NAMESPACE_URL,
        f'tuneconsole:local-album:{("artist", album.casefold())}').hex
    snapshot = {'folders': {'/controlled': {'available': True}}, 'files': {
        local_id: {'root': '/controlled', 'file': local_id + '.wav', 'revision': [1, 2, 3, 4],
                   'title': item['title'], 'artist': item['artist'], 'album': item['album'], 'tagged': True}
        for local_id, item in music_api.music.catalog['tracks'].items()}}
    with store.conn as conn:
        worker_settings.save(conn, local_sources.CONFIG_KEY, json.dumps({'folders': snapshot['folders']}))
        local_sources.publish_albums(conn, snapshot, 1)
    album_id = store.conn.execute("SELECT album_id FROM album_provider_ids WHERE provider='local' AND provider_id=?",
                                  (aid,)).fetchone()[0]
    return album_id, identity, recording, source, remote


def test_local_album_search_filters_scope_and_pages_with_catalog_albums(store, music_api):
    local, *_ = local_album_track(store, music_api, 'one', 'Beta')
    local_album_track(store, music_api, 'two', 'Gamma')
    local_album_track(store, music_api, 'outside', 'Outside', saved=False)
    _, remote = song(store, 'catalog')
    store.collection.cache_album_tracklist('catalog-release', 'Alpha', 'Artist', '2001', [],
                                           entries=[{'entry_id': remote}])
    pages = [music_api.search(SearchMusic(kind='albums', limit=1, offset=i)) for i in range(4)]
    assert [page['results'][0]['title'] for page in pages[:3]] == ['Alpha', 'Beta', 'Gamma']
    assert [page['total'] for page in pages] == [3, 3, 3, 3]
    assert [page['next_offset'] for page in pages] == [1, 2, None, None]
    assert pages[-1]['results'] == []
    descending = music_api.search(SearchMusic(kind='albums', descending=True))['results']
    assert [row['title'] for row in descending] == ['Gamma', 'Beta', 'Alpha']
    filtered = music_api.search(SearchMusic(kind='albums', query='BETA', source='local', artist='art',
        genre='dub', year={'minimum': 2000, 'maximum': 2002}))['results']
    assert len(filtered) == 1 and filtered[0]['id'] == local
    assert filtered[0]['href'].startswith('/album?browse=local-') and filtered[0]['local_available']
    assert len(music_api.search(SearchMusic(kind='albums', query='Beta', source='youtube'))['results']) == 1
    assert not music_api.search(SearchMusic(kind='albums', query='Beta', genre='rock'))['results']
    assert not music_api.search(SearchMusic(kind='albums', query='Beta', year={'minimum': 2002}))['results']


def test_exact_local_and_youtube_album_has_one_all_result(store, music_api):
    _, _, _, _, remote = local_album_track(store, music_api, 'Shared song', 'Shared release')
    store.collection.cache_album_tracklist('shared-release', 'Shared release', 'Artist', '2001', [],
                                           entries=[{'entry_id': remote}])

    all_results = music_api.search(SearchMusic(kind='albums', query='Shared release', source='all'))
    assert len(all_results['results']) == 1
    assert all_results['total'] == 1
    assert all_results['results'][0]['local_available']
    assert all_results['results'][0]['youtube_available']
    assert len(music_api.search(SearchMusic(kind='albums', query='Shared release', source='local'))['results']) == 1
    assert len(music_api.search(SearchMusic(kind='albums', query='Shared release', source='youtube'))['results']) == 1
    track = music_api.search(SearchMusic(query='Shared song'))['results'][0]
    assert track['selected_source']['source_id'] == remote
    assert track['selected_source']['available']


def test_local_album_source_filter_excludes_an_unavailable_local_folder(store, music_api):
    album, local_id, _, local_source, video_source = local_album_track(store, music_api, 'Shared song', 'Shared release')
    store.collection.cache_album_tracklist('shared-release', 'Shared release', 'Artist', '2001', [],
                                           entries=[{'entry_id': video_source}])
    music_api.music.catalog['tracks'][local_id]['available'] = False
    with store.conn:
        store.conn.execute('UPDATE track_sources SET available=0,effective_available=0 WHERE id=?',
                           (local_source,))

    assert music_api.search(SearchMusic(kind='albums', query='Shared release', source='local'))['results'] == []
    all_results = music_api.search(SearchMusic(kind='albums', query='Shared release', source='all'))
    assert len(all_results['results']) == 1
    assert all_results['results'][0]['youtube_available']


def test_youtube_track_source_filter_excludes_an_unavailable_video(store, music_api):
    recording, _ = song(store, 'offline-video')
    store.tracks.upsert_track('offline-video', 'offline-video', 'Artist', available=False)

    result = music_api.search(SearchMusic(kind='tracks', source='youtube', query='offline-video'))
    assert result['results'] == []
    assert music_api.metadata(recording).playback_sources[0]['available'] is False


@pytest.mark.parametrize('kind', ['tracks', 'albums', 'playlists'])
@pytest.mark.parametrize('offline', ['local', 'youtube'])
def test_search_source_availability_is_applied_before_counts_and_pagination(store, music_api, kind, offline):
    album, local_id, _, local_source, video_source = local_album_track(store, music_api, 'shared', 'Release')
    store.collection.cache_album_tracklist('shared', 'Release', 'Artist', None, [], entries=[{'entry_id': video_source}])
    if offline == 'local':
        music_api.music.catalog['tracks'][local_id]['available'] = False
        with store.conn:
            store.conn.execute('UPDATE track_sources SET available=0,effective_available=0 WHERE id=?', (local_source,))
    else:
        store.tracks.upsert_track('shared', 'shared', 'Artist', available=False)
    unavailable = music_api.search(SearchMusic(kind=kind, source=offline, limit=1))
    assert unavailable['results'] == []
    assert unavailable['total'] == 0 and unavailable['next_offset'] is None
    available_source = 'youtube' if offline == 'local' else 'local'
    result = music_api.search(SearchMusic(kind=kind, source=available_source, limit=1))
    assert len(result['results']) == result['total'] == 1
    assert result['results'][0][available_source + '_available']
    assert len(music_api.search(SearchMusic(kind=kind, source='all'))['results']) == 1


@pytest.mark.parametrize('local_titles,remote_titles', [
    (('unverified',), (('same',),)),
    (('same', 'local-only'), (('same',),)),
    (('one', 'two'), (('one',), ('two',))),
])
def test_album_labels_do_not_merge_unverified_partial_or_split_recordings(
        store, music_api, local_titles, remote_titles):
    videos = {}
    for title in local_titles:
        local, _, _, _, videos[title] = local_album_track(store, music_api, title, 'Release')
    for index, titles in enumerate(remote_titles):
        entries = []
        for title in titles:
            if title not in videos:
                _, videos[title] = song(store, title)
            entries.append({'entry_id': videos[title]})
        store.collection.cache_album_tracklist(f'release-{index}', 'Release', 'Artist', None, [], entries=entries)
    result = music_api.search(SearchMusic(kind='albums', query='Release'))
    assert result['total'] == len(remote_titles) + 1
    assert any(row['id'] == local for row in result['results'])
    assert all('_recordings' not in row for row in result['results'])


def test_album_deduplication_precedes_pagination(store, music_api):
    _, _, _, _, video_source = local_album_track(store, music_api, 'shared', 'Shared release')
    local_album_track(store, music_api, 'last', 'Z release')
    store.collection.cache_album_tracklist('shared', 'Shared release', 'Artist', None, [],
                                           entries=[{'entry_id': video_source}])
    pages = [music_api.search(SearchMusic(kind='albums', limit=1, offset=i)) for i in range(3)]
    assert [page['total'] for page in pages] == [2, 2, 2]
    assert [page['next_offset'] for page in pages] == [1, None, None]
    assert [page['results'][0]['title'] for page in pages[:2]] == ['Shared release', 'Z release']
    assert pages[2]['results'] == []


def test_album_search_keeps_catalog_rows_with_missing_metadata(store, music_api):
    _, _, _, _, video_source = local_album_track(store, music_api, 'shared', 'Named release')
    store.collection.cache_album_tracklist('unknown', 'Unknown', 'Artist', None, [], entries=[{'entry_id': video_source}])
    with store.conn:
        store.conn.execute('UPDATE albums SET title=NULL,artist=NULL WHERE id=?', (store.collection.album_id('unknown'),))
    result = music_api.search(SearchMusic(kind='albums'))
    assert result['total'] == 2
    assert [row['title'] for row in result['results']] == ['Named release', None]


def test_local_album_playback_keeps_registry_order_and_rejects_unavailable_members(store, music_api):
    album, first, *_ = local_album_track(store, music_api, 'two', 'Ordered local')
    _, second, *_ = local_album_track(store, music_api, 'one', 'Ordered local')
    request = PlayMusic(kind='album', id=album)
    queue = music_api.queue(request)
    assert [row['videoId'] for row in queue] == ['one', 'two']
    assert {row['albumId'] for row in queue} == {album}
    music_api.music.catalog['tracks'][second]['available'] = False
    assert [row['videoId'] for row in music_api.queue(request)] == ['one', 'two']
    with pytest.raises(ValueError, match='unavailable'):
        music_api.queue(PlayMusic(kind='album', id=album, source='local'))
    assert [row['videoId'] for row in music_api.queue(PlayMusic(kind='album', id=album, source='youtube'))] == ['one', 'two']
    store.tracks.upsert_track('one', 'one', 'Artist', available=False)
    with pytest.raises(ValueError, match='unavailable'):
        music_api.queue(request)


@pytest.mark.parametrize('preferred', ['local', 'youtube'])
def test_automatic_playback_honors_source_preference_without_storage_priority(store, music_api, preferred):
    _, local_id, recording, local, video_source = local_album_track(store, music_api, 'dual', 'Dual album')
    selected = local if preferred == 'local' else video_source
    with store.conn:
        store.conn.execute('UPDATE track_sources SET playback_preferred=1 WHERE id=?', (selected,))

    track, = music_api.search(SearchMusic(query='dual'))['results']
    queue, = music_api.queue(PlayMusic(kind='track', id=recording))
    assert track['selected_source']['source_id'] == selected
    assert queue['sourceId'] == selected
    assert queue['recordingId'] == recording

    # A source-specific play request overrides the automatic choice for that
    # request, and cannot silently play a different source.
    assert music_api.queue(PlayMusic(kind='track', id=recording, source_id=local))[0]['localId'] == local_id
    music_api.music.catalog['tracks'][local_id]['available'] = False
    with pytest.raises(ValueError, match='unavailable'):
        music_api.queue(PlayMusic(kind='track', id=recording, source_id=local))
    assert music_api.queue(PlayMusic(kind='track', id=recording))[0]['videoId'] == 'dual'


def test_automatic_local_album_playback_uses_verified_video_when_file_is_unavailable(store, music_api):
    album, local_id, _, _, _ = local_album_track(store, music_api, 'dual', 'Dual album')
    music_api.music.catalog['tracks'][local_id]['available'] = False

    queue = music_api.queue(PlayMusic(kind='album', id=album, source='all'))
    assert [entry['videoId'] for entry in queue] == ['dual']


def test_automatic_catalog_album_playback_uses_verified_local_copy(store, music_api):
    _, local_id, _, _, video_source = local_album_track(store, music_api, 'dual', 'Dual album')
    store.collection.cache_album_tracklist('dual', 'Dual album', 'Artist', None, [], entries=[{'entry_id': video_source}])
    album = store.collection.album_id('dual')
    store.tracks.upsert_track('dual', 'dual', 'Artist', available=False)
    assert [entry['localId'] for entry in music_api.queue(PlayMusic(kind='album', id=album))] == [local_id]
    with pytest.raises(ValueError, match='unavailable'):
        music_api.queue(PlayMusic(kind='album', id=album, source='youtube'))


@pytest.mark.parametrize('kind,identity', [('track', 'local-' + 'a' * 32), ('playlist', 'local-' + 'a' * 32),
                                          ('album', 'local-invented'), ('album', 0)])
def test_play_contract_rejects_wrong_identity_kind(kind, identity):
    with pytest.raises(ValueError):
        PlayMusic(kind=kind, id=identity)


@pytest.mark.parametrize('damage', ['count', 'order', 'unresolved'])
def test_album_play_never_silently_omits_an_occurrence(store, music_api, damage):
    from yt_playlist.repos import album_tracklists
    _, source = song(store, 'one')
    store.collection.cache_album_tracklist('release', 'Album', 'Artist', None, [], entries=[{'entry_id': source}])
    album = store.collection.album_id('release')
    with store.conn:
        store.conn.execute('UPDATE albums SET current_tracklist_id=NULL WHERE id=?', (album,))
        tracklist = album_tracklists.begin(store.conn, album, 'release', expected_count=2,
                                          order_status='unknown' if damage == 'order' else 'known')
        album_tracklists.occurrence(store.conn, tracklist, entry_id=source, position=0)
        if damage == 'order':
            album_tracklists.occurrence(store.conn, tracklist, entry_id=source, position=1)
        elif damage == 'unresolved':
            album_tracklists.occurrence(store.conn, tracklist, raw_source_ref='missing', position=1)
        album_tracklists.finish(store.conn, tracklist, complete=damage == 'unresolved')
    with pytest.raises(ValueError, match='tracklist'):
        music_api.queue(PlayMusic(kind='album', id=album))


def test_metadata_provenance_reflects_the_current_correction(store, music_api):
    from yt_playlist.repos import metadata_history
    recording, source = song(store, 'observed')
    with store.conn:
        store.conn.execute('UPDATE recordings SET bpm=105 WHERE id=?', (recording,))
        metadata_history.append(store.conn, source, recording, 'bpm', 'acousticbrainz', 'select', 100, 1.)
        metadata_history.append(store.conn, source, recording, 'bpm', 'user', 'edit', 105, 2.)
    bpm = music_api.metadata(recording).audio_attributes['bpm']
    assert (bpm.value, bpm.source, bpm.kind, bpm.unit) == (105, 'user', 'user', 'bpm')
    assert bpm.provenance['changed_at'] == 2.


def test_playlist_creation_saves_order_and_repeats_without_implicit_source_pins(store, music_api):
    a, sa = song(store, 'long', duration_s=900)
    b, sb = song(store, 'second')
    account = store.accounts.get_accounts()[0].id
    result = music_api.create_playlist(CreateMusicPlaylist(name=' User choice ', account_id=account,
        tracks=[{'track_id': a, 'source_id': sa}, {'track_id': b, 'source_id': sb},
                {'track_id': a, 'source_id': sa}]))
    assert result['status'] == 'confirmed'
    playlist = store.playlists.get_playlist(result['playlist_id'])
    assert playlist.title == 'User choice'
    assert playlist.account_id == account and playlist.provider_playlist_id is None
    assert store.playlists.get_playlist_track_ids(playlist.id) == [sa, sb, sa]
    saved = store.playlists.device_playlist(playlist.id)['entries']
    assert all(item['source_pin_id'] is None for item in saved)
    assert all(item['playback_source_policy'] is None for item in saved)


def test_radio_playlist_entries_use_the_same_ordered_pinned_playback_as_music_api(store, music_api):
    from yt_playlist.web.radio_recording_playback import RecordingRadioPlayback

    first, first_source = song(store, 'radio-first')
    second, second_source = song(store, 'radio-second')
    account = store.accounts.get_accounts()[0].id
    playlist = store.playlists.create_device_playlist('On Air', [
        (first_source, first, None, 'youtube', first_source),
        (second_source, second, None, 'youtube', second_source),
        (first_source, first, None, 'youtube', first_source),
    ], account_id=account, generated=True)
    radio = RecordingRadioPlayback(store, lambda: music_api, None, lambda: 0, lambda: None)
    session = SimpleNamespace(local_id=playlist, episode_id='radio-copy')

    ordinary = music_api.queue(PlayMusic(kind='playlist', id=playlist))
    starting = radio.entries(session)
    continuing = radio.entries(session, position=2, count=1)
    assert [row['recordingId'] for row in ordinary] == [first, second, first]
    assert [row['sourceId'] for row in ordinary] == [first_source, second_source, first_source]
    assert [row['occurrenceId'] for row in ordinary] == [row['occurrenceId'] for row in starting]
    assert starting[-1]['sourceId'] == continuing[0]['sourceId'] == first_source
    assert starting[-1]['occurrenceId'] == continuing[0]['occurrenceId']
    assert all(row['radio']['episode_id'] == 'radio-copy' for row in starting + continuing)


def test_saved_exact_pin_fails_closed_and_unpinned_occurrence_uses_available_source(store, music_api):
    _, local_id, recording, local, video_source = local_album_track(store, music_api, 'dual', 'Dual album')
    pid = music_api.create_playlist(CreateMusicPlaylist(name='Recording', tracks=[{
        'track_id': recording, 'source_id': local, 'source_pin_id': local, 'source': 'local',
    }]))['playlist_id']
    occurrence = store.playlists.device_playlist(pid)['entries'][0]['id']
    saved = store.playlists.device_playlist(pid)['entries'][0]
    assert (saved['source_pin_id'], saved['playback_source_policy']) == (local, 'local')
    music_api.music.catalog['tracks'][local_id]['available'] = False
    queued, = music_api.queue(PlayMusic(kind='playlist', id=pid))
    assert queued['recordingId'] == recording and 'sourceId' not in queued
    assert music_api.playlist_source(pid, occurrence) is None
    assert music_api.playlist_source(pid, occurrence, media_id=local_id) is None
    flexible = music_api.create_playlist(CreateMusicPlaylist(name='Automatic', tracks=[{
        'track_id': recording,
    }]))['playlist_id']
    flexible_occurrence = store.playlists.device_playlist(flexible)['entries'][0]['id']
    assert music_api.playlist_source(flexible, flexible_occurrence)['sourceId'] == video_source


def test_saved_source_choice_can_be_recovered_without_changing_occurrence(store, music_api):
    _, local_id, recording, local, video_source = local_album_track(store, music_api, 'choice', 'Choice album')
    pid = music_api.create_playlist(CreateMusicPlaylist(name='Choice', tracks=[{
        'track_id': recording, 'source_pin_id': local,
    }]))['playlist_id']
    before = store.playlists.device_playlist(pid)
    occurrence = before['entries'][0]['id']
    music_api.music.catalog['tracks'][local_id]['available'] = False

    choices = music_api.playlist_source_choices(pid, occurrence)
    assert choices['pin'] == local
    assert {source['source_id'] for source in choices['sources']} == {local, video_source}
    assert music_api.playlist_unavailable_sources(pid)[occurrence]
    assert music_api.playlist_source(pid, occurrence) is None
    with pytest.raises(ActionInputError):
        music_api.set_playlist_source(pid, occurrence, before['content_hash'], pin=local)

    assert music_api.set_playlist_source(pid, occurrence, before['content_hash'])
    after = store.playlists.device_playlist(pid)
    assert after['entries'][0]['id'] == occurrence
    assert after['entries'][0]['recording_id'] == recording
    assert after['entries'][0]['source_pin_id'] is None
    assert occurrence not in music_api.playlist_unavailable_sources(pid)
    assert music_api.playlist_source(pid, occurrence)['sourceId'] == video_source
    assert music_api.set_playlist_source(pid, occurrence, after['content_hash'], pin=video_source)
    assert store.playlists.device_playlist(pid)['entries'][0]['source_pin_id'] == video_source
    pinned = store.playlists.device_playlist(pid)
    assert store.playlists.edit_device_playlist(pid, pinned['content_hash'], 'undo')
    assert store.playlists.device_playlist(pid)['entries'][0]['source_pin_id'] is None


def test_playlist_creation_does_not_depend_on_provider_write(store, music_api):
    a, _ = song(store, 'one')
    result = music_api.create_playlist(CreateMusicPlaylist(name='Saved', account_id=1,
                                                           tracks=[{'track_id': a}]))
    assert result['status'] == 'confirmed'
    assert store.playlists.get_playlist(result['playlist_id']).provider_playlist_id is None
