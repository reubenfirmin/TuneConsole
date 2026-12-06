"""Replay ordinary On Air app slots on a managed private library snapshot."""
import asyncio
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import json
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.test_playlist_mirroring import MirrorClient
from tests.test_radio_one_way_launch import _wait_for, silent_extension  # noqa: F401
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


def test_actual_library_app_slots_refill_without_player_feedback(monkeypatch, silent_extension):
    evidence = {'provider': 'private MirrorClient; no live provider or audible playback',
                'selection': 'real RadioCandidates and RadioPolicy; no ranking substitutes',
                'scope': 'RadioCatalogRepo.starter_library_tracks / shared recording Library scope',
                'rotations': []}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed private library snapshot')
    captured = evidence['managed_library']['created_at']
    evidence['captured_at_utc'] = datetime.fromtimestamp(captured, timezone.utc).isoformat()
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.24.dev0')
    bridge, frames = silent_extension
    store = Store(path)

    def listening_rows():
        # These are the exact-listen and coarse-listen ledgers consumed by
        # HistoryRepo. App slot bookkeeping must not manufacture either kind.
        return {table: store.conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                for table in ('play_events', 'listening_observations')}

    try:
        with closing(store.conn):
            store.init_schema()
            catalog = store.radio_catalog.starter_library_tracks(600)
            seed = next(track for track in catalog if track.get('video_id'))
            evidence['seed'] = {key: seed.get(key) for key in ('key', 'title', 'artist', 'video_id')}
            evidence['starter_count'] = len(catalog)
            clients = {account.id: MirrorClient() for account in store.accounts.get_accounts()}
            assert clients, 'Captured library needs its existing account'
            app = create_app(store, lambda: clients, bridge=bridge, background_work=False)
            with TestClient(app, base_url='http://localhost') as client:
                radio = app.state.ctx.radio
                acknowledgements = Mock()
                monkeypatch.setattr(bridge, 'request_control', acknowledgements)
                monkeypatch.setattr(bridge, 'request_control_sync', acknowledgements)
                before_listening = listening_rows()
                response = client.post('/radio/start', json={
                    'recording_key': seed['key'], 'seed_playback_id': 'c' * 32,
                    'launch_id': 'actual-library-app-slots'})
                assert response.status_code == 200
                started = response.json()
                assert started['ok'], started
                session = radio.session
                evidence['episode_id'] = session.episode_id

                def settled(position):
                    saved = store.playlists.device_playlist(session.local_id)
                    if (session.position != position
                            or len(saved['entries']) != max(0, position) + 3
                            or session.directions.pending or session.directions_worker_active
                            or any(branch is None or len(branch['tracks']) != 6
                                   for branch in session.directions.slots)):
                        return False
                    videos = [track['video_id'] for track in session.tracks if track.get('video_id')]
                    return any(frame.get('type') == 'radio-session'
                               and frame.get('videoIds') == videos for frame in frames)

                _wait_for(lambda: settled(-1), 'Actual library launch did not prepare its queue and streams',
                          timeout=150)
                active = session.directions.active
                source_id = session.directions.slots[active]['id']
                prefix = deepcopy(store.playlists.device_playlist(session.local_id)['entries'])
                for position in range(3):
                    saved = store.playlists.device_playlist(session.local_id)
                    event = {'episode_id': session.episode_id, 'occurrence_id': saved['entries'][position]['id']}
                    response = client.post('/radio/rotate', json=event)
                    assert response.status_code == 200 and response.json()['ok'], response.text
                    _wait_for(lambda: settled(position),
                              f'Actual library slot {position} did not refill', timeout=90)
                    saved = store.playlists.device_playlist(session.local_id)
                    assert saved['entries'][:len(prefix)] == prefix
                    prefix = deepcopy(saved['entries'])
                    assert session.directions.active == active
                    branch = session.directions.slots[active]
                    assert branch['id'] == source_id
                    assert [track['key'] for track in branch['tracks'][:2]] == [
                        track['key'] for track in session.tracks[position + 1:position + 3]]
                    heard = {track['key'] for track in session.heard}
                    assert not heard.intersection(track['key'] for track in branch['tracks'])
                    evidence['rotations'].append({'position': position, 'transition': session.transition,
                        'saved_recordings': [entry['identity_key'] for entry in saved['entries']],
                        'source_id': source_id,
                        'source_preview': [{key: track.get(key) for key in ('key', 'title', 'artist')}
                                           for track in branch['tracks']],
                        'preview_lengths': [len(row['tracks']) for row in session.directions.slots]})
                    repeated = client.post('/radio/rotate', json=event)
                    assert repeated.status_code == 200 and repeated.json() == {'ok': True, 'changed': False}
                    assert bridge.now_playing is None and bridge.now_playing_seen_at is None

                assert radio.work.wait(10)
                asyncio.run_coroutine_threadsafe(asyncio.sleep(0), bridge._loop).result(3)
                acknowledgements.assert_not_called()
                assert bridge._pending == {}
                assert listening_rows() == before_listening
                evidence.update(listening_before=before_listening, listening_after=listening_rows(),
                    queue_commands=[frame for frame in frames if frame.get('type') == 'radio-session'],
                    now_playing=bridge.now_playing, status='passed')
    except BaseException as exc:
        evidence.update(status='failed', error=repr(exc))
        raise
    finally:
        report_file('radio-app-slots-actual.json').write_text(json.dumps(evidence, indent=2))
