"""Independent review of prepared continuation with a delayed playing ACK."""
import json
from pathlib import Path
from threading import Event, Thread

from fastapi.testclient import TestClient

from yt_playlist.web.app import create_app


def test_second_saved_successor_does_not_wait_for_delayed_playing_ack(store, pytestconfig):
    for index in range(5):
        store.tracks.upsert_track(f'ack-lag-{index}', f'Song {index}', f'Artist {index}',
                                  duration_s=180, available=True)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        started = radio.start(recording_key=store.radio_catalog.starter_library_tracks(600)[0]['key'])
        first = started['entries'][0]
        assert radio.recording_transition(started['episode_id'], first['occurrenceId'])['ok']
        assert radio.work.wait(10)
        saved = store.playlists.device_playlist(started['local_id'])
        assert len(saved['entries']) >= 3
        second, third = saved['entries'][1:3]
        assert client.post('/radio/continue', json={
            'episode_id': started['episode_id'], 'occurrence_id': first['occurrenceId'],
        }).json()['entries'][0]['occurrenceId'] == second['id']
        assert radio.session.position == 0
        finished, results = Event(), []

        def next_request():
            try:
                results.append(client.post('/radio/continue', json={
                    'episode_id': started['episode_id'], 'occurrence_id': second['id'],
                }).json())
            finally:
                finished.set()

        # Browser evidence establishes actual second-song output while the
        # first acknowledgement waits here. Isolate that continuation boundary.
        with radio.operation:
            request = Thread(target=next_request)
            request.start()
            completed_before_planner_release = finished.wait(1)
        request.join(10)
        assert finished.is_set() and len(results) == 1
        assert results[0]['ok'] and results[0]['entries'][0]['occurrenceId'] == third['id']
        if report_path := pytestconfig.getoption('--junitxml'):
            Path(report_path).with_suffix('.json').write_text(json.dumps({
                'second_occurrence': second['id'], 'prepared_third_occurrence': third['id'],
                'completed_before_planner_release': completed_before_planner_release,
                'result_after_release': results[0]['entries'][0],
            }, indent=2))
        assert completed_before_planner_release, 'An already saved successor waited for the planner'
