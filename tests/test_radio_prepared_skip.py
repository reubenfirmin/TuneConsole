"""Prepared On Air successors remain usable while the planner is busy."""
from threading import Event, Thread
import time

import pytest
from fastapi.testclient import TestClient

from tests.test_local_source_storage import snapshot
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('source', ['youtube', 'local'])
def test_committed_successor_does_not_wait_for_planner_or_append(store, tmp_path, monkeypatch, source):
    if source == 'local':
        store.tracks.publish_local_music(snapshot(tmp_path), 10)
    else:
        for i in range(4):
            store.tracks.upsert_track(f'prepared-{i}', f'Song {i}', f'Artist {i}',
                                      duration_s=180, available=True)
    app = create_app(store, lambda: {}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        rows = store.radio_catalog.starter_library_tracks(600)
        started = radio.start(recording_key=rows[0]['key'])
        first = started['entries'][0]
        assert radio.rotate_recording(started['episode_id'], first['occurrenceId'])['ok']
        deadline = time.monotonic() + 10
        while radio.session.directions_worker_active and time.monotonic() < deadline:
            time.sleep(.01)
        assert not radio.session.directions_worker_active
        saved = store.playlists.device_playlist(started['local_id'])
        assert len(saved['entries']) >= 2
        expected = saved['entries'][1]['id']

        def unexpected(*args, **kwargs):
            pytest.fail('A saved successor must not run feedback or forward planning')

        monkeypatch.setattr(radio.policy, 'feedback', unexpected)
        monkeypatch.setattr(radio.recordings, 'fill_forward', unexpected)
        finished, results = Event(), []

        def continue_playback():
            try:
                for _ in range(2):
                    results.append(client.post('/radio/continue', json={
                        'episode_id': started['episode_id'], 'occurrence_id': first['occurrenceId'],
                    }).json())
            finally:
                finished.set()

        # The worker holds this lock during a provider append. Its release
        # must not be necessary to obtain the already saved successor.
        with radio.operation:
            request = Thread(target=continue_playback)
            request.start()
            completed_while_busy = finished.wait(3)
        request.join(10)
        assert completed_while_busy
        assert len(results) == 2
        assert all(result['ok'] and result['entries'][0]['occurrenceId'] == expected for result in results)
        assert all(result['entries'][0]['source'] == source for result in results)
        assert store.playlists.device_playlist(started['local_id'])['entries'] == saved['entries']
        assert radio.session.position == 0
        assert len(radio.session.heard) == 1


@pytest.mark.parametrize('caller', ['transition_fallback', 'resume'])
def test_transition_fallback_and_resume_never_deadlock_against_finalizer(store, monkeypatch, caller):
    from types import SimpleNamespace
    from yt_playlist.core.worker_coordinator import finalizer

    for i in range(4):
        store.tracks.upsert_track(f'lock-{i}', f'Song {i}', f'Artist {i}', duration_s=180, available=True)
    app = create_app(store, lambda: {}, background_work=False)
    with TestClient(app, base_url='http://localhost'):
        radio = app.state.ctx.radio
        rows = store.radio_catalog.starter_library_tracks(600)
        started = radio.start(recording_key=rows[0]['key'])
        first = started['entries'][0]
        assert radio.rotate_recording(started['episode_id'], first['occurrenceId'])['ok']
        deadline = time.monotonic() + 10
        while radio.session.directions_worker_active and time.monotonic() < deadline:
            time.sleep(.01)
        assert not radio.session.directions_worker_active
        saved = store.playlists.device_playlist(started['local_id'])
        tail_occurrence = saved['entries'][-1]['id']

        entered_db, release_finalizer = Event(), Event()
        original_device_playlist = store.playlists.device_playlist
        operation_held_during_db = []

        def checked_device_playlist(playlist_id):
            if radio.operation.acquire(blocking=False):
                radio.operation.release()
            else:
                operation_held_during_db.append(True)
            entered_db.set()
            return original_device_playlist(playlist_id)

        monkeypatch.setattr(store.playlists, 'device_playlist', checked_device_playlist)

        # Hold store._lock on the worker coordinator while invoking the real
        # @finalizer feedback publisher (store._lock -> radio.operation).
        @finalizer
        def contending_finalizer():
            release_finalizer.wait(3)
            radio._publish_recording_feedback(
                radio.session, radio.session.candidates,
                SimpleNamespace(eligibility_at=0.0, blocked=set(), muted=set(),
                                update=SimpleNamespace(changed=False, blocked=set(),
                                                       strengths={}, seen=set())))

        coord_future = radio.work.submit(contending_finalizer)
        completed, outcome = Event(), []

        def invoke():
            try:
                if caller == 'transition_fallback':
                    outcome.append(radio.recording_transition(
                        started['episode_id'], tail_occurrence, advance=True))
                else:
                    outcome.append(radio.recording_resume(
                        started['local_id'], started['episode_id'], 0))
            finally:
                completed.set()

        thread = Thread(target=invoke)
        thread.start()
        assert entered_db.wait(3)
        release_finalizer.set()
        assert completed.wait(5), f'{caller} deadlocked against @finalizer'
        thread.join(5)
        coord_future.result(5)
        assert not operation_held_during_db
        assert outcome
        if caller == 'resume':
            assert outcome[0]['ok'] and outcome[0]['entries']
        else:
            assert outcome[0]['ok'] is False and outcome[0]['entries'] == []



