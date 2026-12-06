"""A saved repeated occurrence must remain in the active preview prefix."""
import json

from tests.test_radio_direction_jobs import session


def test_completed_refill_preserves_two_identical_saved_next_occurrences():
    current, listening = session()
    repeated = current.tracks[1]
    current.tracks = [current.tracks[0], repeated, repeated]
    current.selected = list(current.tracks)
    expected = current.tracks[1:3]

    result = listening.prepare_direction(current, 0, cancelled=lambda: False)
    assert listening.publish_direction(current, result)

    assert current.directions.slots[0]['tracks'][:2] == expected


def test_normal_http_preview_matches_repeated_saved_playlist_occurrences(
        file_backed_store, record_property):
    from fastapi.testclient import TestClient

    from tests.home_fixture_support import returning_listener
    from tests.test_radio_recordings import wait_for_preparation
    from yt_playlist.core.music_api_contract import CreateMusicPlaylist, TrackSelection
    from yt_playlist.library.music_api_composition import music_api
    from yt_playlist.web.app import create_app

    store = file_backed_store
    returning_listener(store, 'radio')
    for index in range(9):
        store.tracks.upsert_track(f'repeat-preview-{index}', f'Saved song {index}',
                                  f'Saved artist {index}', duration_s=180)
    app = create_app(store, dict, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        api = music_api(app.state.ctx)
        rows = store.radio_catalog.starter_library_tracks(600)
        ordered = [rows[0], rows[1], rows[1], *rows[2:6]]
        created = api.create_playlist(CreateMusicPlaylist(
            name='Saved repeated upcoming songs', tracks=[
                TrackSelection(track_id=row['recording_id'], source_id=row['id'])
                for row in ordered]))
        response = client.post('/radio/start', json={'playlist_id': created['playlist_id']})
        assert response.status_code == 200
        started = response.json()
        assert started['ok'], started
        first = started['entries'][0]
        radio = app.state.ctx.radio
        # Launch, rotation, and the rendered state use the normal HTTP routes.
        # Supply the shared player's first-occurrence slot update via /radio/rotate;
        # this does not simulate an extension connection.
        acknowledged = client.post('/radio/rotate', json={
            'episode_id': started['episode_id'], 'occurrence_id': first['occurrenceId']})
        assert acknowledged.status_code == 200 and acknowledged.json()['ok'], acknowledged.text
        wait_for_preparation(radio)
        response = client.get('/radio/status')
        assert response.status_code == 200
        state = response.json()
        active = next(branch for branch in state['directions'] if branch['active'])
        saved = store.playlists.device_playlist(started['local_id'])['entries']
        assert saved[1]['id'] != saved[2]['id']
        assert saved[1]['recording_id'] == saved[2]['recording_id']
        expected = [track['key'] for track in radio.session.tracks[1:3]]
        observed = [track['key'] for track in active['tracks'][:2]]
        record_property('observed', json.dumps({
            'entry': 'POST /radio/start, POST /radio/rotate, GET /radio/status',
            'controlled_input': 'First-occurrence slot update through POST /radio/rotate',
            'expected_next_recordings': expected, 'displayed_next_recordings': observed,
            'saved_occurrences': [{'id': row['id'], 'recording_id': row['recording_id']}
                                  for row in saved[:3]],
        }))
        assert observed == expected
