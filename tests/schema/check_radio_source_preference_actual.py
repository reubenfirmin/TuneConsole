"""Inspect and replay On Air source selection in a private library snapshot."""
import json
import sqlite3
from contextlib import closing

import pytest

from tests.library_image.fixtures import managed_database, report_file


def test_reported_first_recording_sources():
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        occurrence = conn.execute('''
            SELECT i.*,s.source_type,s.video_id,s.local_id,s.playback_preferred,
                r.title,r.artist,scope.radio_origin
            FROM playlist_items i JOIN track_sources s ON s.id=i.track_source_id
            JOIN recordings r ON r.id=COALESCE(i.recording_id,s.recording_id)
            JOIN playlists p ON p.id=i.playlist_id
            JOIN playlist_scopes scope ON scope.id=p.playlist_scope_id
            WHERE i.id=77341 AND p.id=944
        ''').fetchone()
        assert occurrence is not None, 'Capture must include the reported December 2 episode'
        evidence['occurrence'] = dict(occurrence)
        evidence['sources'] = [dict(row) for row in conn.execute('''
            SELECT s.id,s.recording_id,s.source_type,s.video_id,s.local_id,s.available,
                s.playback_preferred,t.available AS playback_available
            FROM track_sources s JOIN catalog_tracks t ON t.id=s.id
            WHERE s.recording_id=? ORDER BY s.id
        ''', (occurrence['recording_id'],))]
    report_file('on-air-source-preference.json').write_text(json.dumps(evidence, indent=2))


def test_reported_recording_uses_existing_youtube_copy(monkeypatch):
    from fastapi.testclient import TestClient
    from tests.test_playlist_mirroring import MirrorClient
    from yt_playlist.core import updatecheck
    from yt_playlist.core.store import Store
    from yt_playlist.library.music_api_composition import music_api
    from yt_playlist.web.app import create_app

    evidence = {'provider': 'controlled MirrorClient; no audible playback'}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        account = next(row for row in store.accounts.get_accounts() if row.is_master)
        app = create_app(store, lambda: {account.id: MirrorClient()}, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            resolved = music_api(app.state.ctx).playlist_source(944, 77341)
            assert resolved['recordingId'] == 18651
            assert resolved['source'] == 'youtube'
            assert resolved['videoId'] in {'wFgV7Jifq9k', '3uc2enHCVNc'}
            projection = store.playlists.transfer_projection(944)
            assert projection[0][0]['video_id'] == resolved['videoId']
            evidence.update(resolved=resolved, projected=projection[0][0])
    report_file('on-air-existing-source-replay.json').write_text(json.dumps(evidence, indent=2))


def test_reported_recording_uses_youtube_when_a_copy_becomes_available(monkeypatch):
    from fastapi.testclient import TestClient
    from tests.test_playlist_mirroring import MirrorClient
    from tests.test_radio_playlist_mirror_playback import _dispatch
    from yt_playlist.core import updatecheck
    from yt_playlist.core.store import Store
    from yt_playlist.library.music_api_composition import music_api
    from yt_playlist.repos import track_sources
    from yt_playlist.web.app import create_app
    from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN

    evidence = {'provider': 'controlled MirrorClient', 'extension': 'controlled WebSocket; no audible playback'}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        original = store.conn.execute('SELECT i.*,r.identity_key FROM playlist_items i '
            'JOIN recordings r ON r.id=i.recording_id WHERE i.id=77341').fetchone()
        assert original is not None
        recording = original['recording_id']
        # Controlled source availability changes only this private snapshot.
        video = 'srcpref00001'
        store.tracks.upsert_track(video, 'Motorcycle Emptiness', 'Manic Street Preachers', available=True, duration_s=240)
        with store.conn:
            track_sources.reassign(store.conn, video, recording)
            store.conn.execute('UPDATE track_sources SET playback_preferred=(id=?) WHERE recording_id=?',
                               (original['track_source_id'], recording))
        account = next(row for row in store.accounts.get_accounts() if row.is_master)
        remote = MirrorClient()
        app = create_app(store, lambda: {account.id: remote}, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            api = music_api(app.state.ctx)
            resolved = api.playlist_source(944, 77341)
            assert resolved['recordingId'] == recording and resolved['videoId'] == video
            assert store.playlists.transfer_projection(944)[0][0] == {'local_id': 77341, 'video_id': video}
            started = app.state.ctx.radio.start(recording_key=original['identity_key'])
            assert started['ok'] and app.state.ctx.radio.work.wait(30)
            first, = started['entries']
            assert first['recordingId'] == recording and first['videoId'] == video
            with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as extension:
                _, query = _dispatch(client, extension, first)
                assert query == {'v': [video], 'list': ['PL_MIRROR_1'], 'index': ['0']}
            evidence.update(original_playlist=944, original_occurrence=77341, recording=recording,
                            resolved_existing_occurrence=resolved, launched_entry=first, navigation=query,
                            source_change='Controlled YouTube copy attached to the reported recording in a private snapshot')
    report_file('on-air-source-replay.json').write_text(json.dumps(evidence, indent=2))
