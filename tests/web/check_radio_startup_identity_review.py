"""Challenge the startup rejection repair beyond heard identity-only checks."""
from copy import deepcopy

from fastapi.testclient import TestClient

from tests.test_radio_playlist_mirror_playback import MirrorClient
from yt_playlist.web.app import create_app


def test_rejected_startup_preserves_other_heard_fields_and_retry_adds_no_saved_occurrence(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    for index in range(5):
        store.tracks.upsert_track(f'review-{index}', f'Song {index}', f'Artist {index}',
                                  duration_s=180, available=True)
    app = create_app(store, lambda: {account: MirrorClient()}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        rows = {row['video_id']: row for row in store.radio_catalog.starter_library_tracks(600)}
        successors = iter(rows[f'review-{index}'] for index in range(1, 5))
        monkeypatch.setattr(radio.policy, 'next_track', lambda _: next(successors, None))
        started = radio.start(recording_key=rows['review-0']['key'])
        first = started['entries'][0]
        assert radio.recording_transition(started['episode_id'], first['occurrenceId'])['ok']
        assert radio.work.wait(10)

        def heard_without_artist_hydration():
            return deepcopy([{key: value for key, value in track.items() if key != 'artist_ids'}
                             for track in radio.session.heard])

        heard = heard_without_artist_hydration()
        saved = deepcopy(store.playlists.device_playlist(started['local_id']))
        request = {'episode_id': started['episode_id'], 'occurrence_id': first['occurrenceId']}
        for _ in range(2):
            rejected = client.post('/radio/continue', json={**request,
                'unplayed': True, 'unplayed_reason': 'startup_timeout'}).json()
            assert not rejected['ok'] and rejected['entries'] == []
        assert heard_without_artist_hydration() == heard
        assert radio.session.position == 0
        assert not any(track.get('unplayed') for track in radio.session.tracks)
        assert store.playlists.device_playlist(started['local_id']) == saved

        continued = client.post('/radio/continue', json=request).json()
        assert continued['ok'] and continued['entries'][0]['videoId'] == 'review-1'
        assert radio.work.wait(10)
        after = deepcopy(store.playlists.device_playlist(started['local_id']))
        retried = client.post('/radio/continue', json=request).json()
        assert retried['ok'] and retried['entries'] == continued['entries']
        assert radio.work.wait(10)
        assert store.playlists.device_playlist(started['local_id']) == after
        assert heard_without_artist_hydration() == heard
        occurrences = [entry['id'] for entry in after['entries']]
        assert len(occurrences) == len(set(occurrences))
