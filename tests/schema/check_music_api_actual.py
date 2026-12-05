"""Read the local music contract against a managed private library snapshot."""
from contextlib import closing
import json
from time import perf_counter
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.controllers.music_api import MusicAPI
from yt_playlist.core.music_api_contract import AppendMusicPlaylist, CreateMusicPlaylist, PlayMusic, SearchMusic
from yt_playlist.core.store import Store
from yt_playlist.core import updatecheck
from yt_playlist.repos import track_sources
from yt_playlist.repos.music_api import MusicAPIRepo
from yt_playlist.web.app import create_app


def test_actual_library_search_and_metadata():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        api = MusicAPI(MusicAPIRepo(store), profiles=store.musical_profiles, tracks=store.tracks,
            playlists=store.playlists.repository, music=SimpleNamespace(catalog={'tracks': {}, 'copies': {}}))
        timings = {}
        for scope in ('library', 'library_discovery'):
            expected = store.conn.execute('''SELECT COUNT(DISTINCT r.id) FROM recordings r
                JOIN track_sources s ON s.recording_id=r.id WHERE r.redirect_recording_id IS NULL
                AND (r.has_saved_source OR r.has_eligible_listen OR r.in_collection_album
                ''' + ('OR r.discovery_entry_id IS NOT NULL' if scope == 'library_discovery' else '') + ')').fetchone()[0]
            start = perf_counter()
            result = api.search(SearchMusic(scope=scope, limit=200))
            timings[scope] = {'milliseconds': round((perf_counter() - start) * 1000, 2), 'total': result['total']}
            assert result['total'] == expected
            assert len(result['results']) == min(expected, 200)
            assert len({row['track_id'] for row in result['results']}) == len(result['results'])
        for metric in ('bpm', 'vibe.relax', 'prediction.energize'):
            start = perf_counter()
            result = api.search(SearchMusic(scope='library_discovery', metrics={metric: {'minimum': 0}},
                                            sort=metric, descending=True, limit=200))
            values = [row['metrics'][metric] for row in result['results']]
            assert values == sorted(values, reverse=True)
            assert all(value is not None and value >= 0 for value in values)
            timings[metric] = {'milliseconds': round((perf_counter() - start) * 1000, 2), 'total': result['total']}
        sample = api.search(SearchMusic(limit=5))['results']
        for row in sample:
            metadata = api.metadata(row['track_id'])
            assert metadata.track_id == row['track_id'] and metadata.playback_sources
            assert metadata.contract_version == 'tuneconsole.track.v1'
            # The full contract must be serializable, including existing profile documents.
            json.loads(metadata.model_dump_json())
        for kind in ('albums', 'playlists'):
            start = perf_counter()
            result = api.search(SearchMusic(kind=kind))
            timings[kind] = {'milliseconds': round((perf_counter() - start) * 1000, 2), 'total': result['total']}
        # Exercise the unified album read on the full catalog, with one controlled
        # registered local copy of an existing album member. No audio is played.
        album = api.search(SearchMusic(kind='albums', limit=1))['results'][0]
        member = store.conn.execute('''SELECT COALESCE(s.recording_id,at.recording_id)
            FROM album_tracks at LEFT JOIN track_sources s ON s.id=at.entry_id
            WHERE at.album_id=? LIMIT 1''', (album['id'],)).fetchone()[0]
        local_id = 'local-' + 'a' * 32
        with store.conn:
            source = track_sources.create(store.conn, member, None,
                                          None, 'Controlled local copy', album['artist'],
                                          local={'local_id': local_id, 'local_root': '/controlled',
                                                 'local_path': '/controlled/copy.wav',
                                                 'local_revision': '[1,2,3,4]', 'local_details': '{}',
                                                 'local_present': 1})
            store.conn.execute('UPDATE track_sources SET available=1 WHERE id=?', (source,))
        entry = {'localId': local_id, 'available': True, 'thumbnail': None}
        api.music.catalog['tracks'][local_id] = entry
        start = perf_counter()
        result = api.search(SearchMusic(kind='albums'))
        timings['albums_with_local'] = {'milliseconds': round((perf_counter() - start) * 1000, 2),
                                       'total': result['total']}
        assert result['total'] == timings['albums']['total']
        merged = api.search(SearchMusic(kind='albums', query=album['title'], source='local'))['results']
        assert any(row['id'] == album['id'] and row['local_available'] for row in merged)
        assert all(row['id'] != local_id for row in merged)
        report.update(timings=timings, metadata_samples=len(sample))
        report_file('music-api.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2))


def test_actual_library_created_playlist_resolves_selected_recordings(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        api = MusicAPI(MusicAPIRepo(store), profiles=store.musical_profiles, tracks=store.tracks,
            playlists=store.playlists.repository, music=SimpleNamespace(catalog={'tracks': {}, 'copies': {}}))
        selections = []
        for title, artist in (('Bad Timing', 'We Are Jazz'), ('K-Pax', 'Man Of No Ego'),
                              ('A Taste of the Dusk', 'M83')):
            rows = api.search(SearchMusic(query=title, source='youtube', limit=200))['results']
            matches = [row for row in rows if row['title'].casefold() == title.casefold()
                       and row['artist'].casefold() == artist.casefold()]
            assert len(matches) == 1, matches
            row = matches[0]
            metadata = api.metadata(row['track_id'])
            selected = next(source for source in metadata.playback_sources
                            if source['source'] == 'youtube' and source['available'])
            selections.append({'track_id': row['track_id'], 'source': 'youtube',
                               'source_id': selected['source_id']})
        saved = api.create_playlist(CreateMusicPlaylist(name='MCP isolated playback check', tracks=selections[:1]))
        assert saved['status'] == 'confirmed', saved
        before = store.playlists.device_playlist(saved['playlist_id'])
        appended = api.append_playlist(AppendMusicPlaylist(playlist_id=saved['playlist_id'], tracks=selections[1:]))
        assert appended['status'] == 'confirmed' and appended['added'] == 2, appended
        assert store.playlists.device_playlist(saved['playlist_id'])['entries'][0]['id'] == before['entries'][0]['id']
        queues = {}
        for source in ('all', 'youtube'):
            queue = api.queue(PlayMusic(kind='playlist', id=saved['playlist_id'], source=source))
            assert [entry['recordingId'] for entry in queue] == [row['track_id'] for row in selections]
            for entry in queue:
                resolved = api.playlist_source(saved['playlist_id'], entry['occurrenceId'])
                assert resolved['recordingId'] == entry['recordingId']
                assert resolved['videoId'] == entry['videoId']
                assert resolved['playbackContext'] == entry['playbackContext'] == {
                    'kind': 'playlist', 'title': 'MCP isolated playback check', 'url': saved['href']}
            queues[source] = queue
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://127.0.0.1') as client:
            started = perf_counter()
            response = client.get('/radio/status')
            fields = ('active', 'stopped', 'episode_id', 'local_id', 'ok')
            report['radio_handoff'] = {'status': response.status_code,
                                      'body': {key: response.json().get(key) for key in fields},
                                      'milliseconds': (perf_counter() - started) * 1000}
            assert response.status_code == 200
            if response.json().get('active'):
                radio = app.state.ctx.radio
                radio.join()
                episode = response.json()['episode_id']
                started = perf_counter()
                stopped = client.post('/radio/stop', json={'episode_id': episode})
                report['radio_stop'] = {'status': stopped.status_code,
                                       'body': {key: stopped.json().get(key) for key in fields},
                                       'milliseconds': (perf_counter() - started) * 1000}
                assert stopped.status_code == 200
                assert stopped.json()['ok'] and stopped.json()['stopped']
                assert radio.work.wait(10)
                assert store.playlists.remove_playlist(stopped.json()['local_id'])
                radio.session = None
                radio.persistence.last_saved = None
                radio.join()
                repeated = client.post('/radio/stop', json={'episode_id': episode})
                assert repeated.status_code == 200
                assert repeated.json()['ok'] and repeated.json()['stopped']
                report['collected_radio_handoff'] = {key: repeated.json().get(key) for key in fields}
        report.update(selections=selections, saved=saved, appended=appended, queues=queues)
        report_file('music-api-created-playlist.json').write_text(json.dumps(report, indent=2) + '\n')


def test_actual_library_mcp_radio_uses_the_normal_session(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://127.0.0.1') as client:
            seeds = client.get('/radio/seeds').json()['tracks']
            assert seeds
            seed = seeds[0]
            with client.websocket_connect('ws://127.0.0.1/api/music/player') as player, ThreadPoolExecutor(max_workers=1) as worker:
                started = perf_counter()
                task = worker.submit(client.post, '/api/music/radio/start', json={'track_id': seed['recording_id']})
                command = player.receive_json()
                entry = command['entries'][0]
                assert entry['recordingId'] == seed['recording_id']
                assert entry['radio']['episode_id'] == command['radio']['episode_id']
                assert command['radio']['active'] and command['radio']['app_owned']
                assert store.playlists.device_playlist(entry['playlistId'])['entries'][0]['id'] == entry['occurrenceId']
                # Audio confirmation is controlled here; the real stdio/browser
                # checks exercise dispatch and audible output independently.
                player.send_json({'id': command['id'], 'status': 'playing', 'source': entry['source']})
                result = task.result(timeout=45).json()
                assert result['status'] == 'playing' and result['episode_id'] == entry['radio']['episode_id']
                report.update(seed=seed, entry=entry, result=result,
                              milliseconds=(perf_counter() - started) * 1000,
                              audio_confirmation='controlled websocket acknowledgement')
            state = client.get('/radio/status').json()
            assert state['episode_id'] == result['episode_id'] and state['active']
            stopped = client.post('/radio/stop', json={'episode_id': result['episode_id']}).json()
            assert stopped['stopped']
        report_file('music-api-radio.json').write_text(json.dumps(report, indent=2) + '\n')
