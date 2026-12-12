"""Ordinary controls dispatch once; observations own presentation and history."""
import time
from unittest.mock import Mock

import pytest
from starlette.testclient import TestClient

from tests.web.test_bridge_route import _app, _library_app, _receive_json, _send_at, _wait_for
from yt_playlist.core.bridge import Bridge
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


@pytest.mark.parametrize(('path', 'payload', 'expected'), [
    ('/now-playing/toggle?action=pause&videoId=song', None,
     dict(type='playpause', action='pause', videoId='song')),
    ('/now-playing/toggle?action=play&videoId=song&playlist=PL&queueIndex=3', None,
     dict(type='playpause', action='play', videoId='song', playlist='PL', queueIndex=3)),
    ('/now-playing/toggle?action=play&resume=true&videoId=song', None,
     dict(type='playpause', action='play', videoId='song', resumeOnly=True)),
    ('/now-playing/seek?videoId=song&position=45', None,
     dict(type='playpause', action='seek', videoId='song', position=45)),
    ('/now-playing/next', {'videoId': 'song'}, dict(type='next', videoId='song')),
])
def test_http_controls_finish_before_any_reply_or_sensor(monkeypatch, path, payload, expected):
    bridge = Bridge()
    acknowledgements = Mock(side_effect=AssertionError('ordinary controls cannot wait for feedback'))
    monkeypatch.setattr(bridge, 'request_control', acknowledgements)
    monkeypatch.setattr(bridge, 'request_control_sync', acknowledgements)
    with TestClient(_app(bridge)) as client, client.websocket_connect(
            '/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        assert bridge.now_playing is None
        assert client.post(path, json=payload).json() == {'ok': True}
        assert _receive_json(ws) == expected
        assert bridge.now_playing is None and not bridge._pending
        acknowledgements.assert_not_called()


@pytest.mark.parametrize('token', [None, 'a1' * 16])
def test_play_uses_app_token_or_creates_one_without_provider_feedback(store, token):
    bridge = Bridge()
    store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Artist', duration_s=180, available=True)
    with TestClient(_library_app(store, bridge=bridge), base_url='http://localhost') as client, client.websocket_connect(
            '/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        payload = dict(url='https://music.youtube.com/watch?v=song', mixed=True)
        if token is not None:
            payload['playbackId'] = token
        response = client.post('/play', json=payload).json()
        frame = _receive_json(ws)
        assert response['ok'] and response['playback_id'] == frame['playbackId']
        assert len(frame['playbackId']) == 32
        if token is not None:
            assert frame['playbackId'] == token
        assert bridge.now_playing is None and not bridge._pending


@pytest.mark.parametrize('token', ['', True, 42, 'a' * 31, 'A' * 32, 'a' * 33,
                                 '12345678-1234-1234-1234-123456789abc'])
def test_invalid_app_playback_token_cannot_dispatch(token, monkeypatch):
    bridge = Bridge()
    dispatch = Mock(side_effect=AssertionError('invalid tokens must be rejected before dispatch'))
    monkeypatch.setattr(bridge, 'send_control', dispatch)
    with TestClient(_app(bridge)) as client:
        assert client.post('/play', json=dict(url='https://music.youtube.com/watch?v=song',
            mixed=True, playbackId=token)).json() == {'ok': False}
    dispatch.assert_not_called()


@pytest.mark.parametrize('position', ['-1', 'nan', 'inf'])
def test_invalid_seek_does_not_dispatch(position):
    bridge = Bridge()
    with TestClient(_app(bridge)) as client:
        assert client.post('/now-playing/seek?videoId=song&position=' + position).json() == {'ok': False}
        assert not bridge._pending


@pytest.mark.parametrize('changes', [
    {'playlist_id': True}, {'occurrence_id': '1'}, {'occurrence_id': 0},
    {'video_id': 'provider-song'}, {'playing': {'paused': False}},
])
def test_playlist_slot_accepts_only_positive_application_identity(changes):
    with TestClient(_app(Bridge())) as client:
        response = client.post('/playlists/playing-slot', json={
            'playlist_id': 1, 'occurrence_id': 1, **changes})
        assert response.status_code == 422


def test_observations_update_card_and_history_without_preparation_or_queue_commands(store, monkeypatch):
    store.accounts.upsert_account('Main', None, True)
    video = 'a1234567890'
    store.tracks.upsert_track(video, 'Song', 'Artist', duration_s=180, available=True)
    bridge, clock = Bridge(), [1000.]
    app = _library_app(store, bridge=bridge, now_fn=lambda: clock[0])
    with TestClient(app) as client:
        ctx = app.state.ctx
        forbidden = Mock(side_effect=AssertionError('observations cannot schedule or mutate playback'))
        monkeypatch.setattr(ctx.radio, 'observe_playback', forbidden, raising=False)
        monkeypatch.setattr(ctx.radio, 'prepare', forbidden)
        monkeypatch.setattr(ctx.radio, 'recording_transition', forbidden)
        # First Sounds no longer offers a heartbeat preparation path.
        assert not hasattr(ctx.first_sounds, 'prepare')
        with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
            monkeypatch.setattr(bridge, 'send_control', forbidden)
            frame = dict(videoId=video, title='Song', artist='Artist', brandKnown=True,
                         brandId='', videoVerified=True, outputReady=True, paused=False,
                         position=12, timeZone='UTC')
            _send_at(ws, bridge, clock, 1000., {'type': 'play', **frame}, 1)
            _send_at(ws, bridge, clock, 1005., {'type': 'now-heartbeat', **frame, 'position': 17}, 2)
            assert bridge.now_playing['video_id'] == video
            assert bridge.now_playing['position'] == 17
            _wait_for(lambda: len(store.history.play_events_since(0)) == 1)
            assert store.history.play_events_since(0)[0]['video_id'] == video
            forbidden.assert_not_called()


@pytest.mark.parametrize('failure', ['media_decode', 'media_unsupported', 'youtube_unplayable'])
def test_local_handoff_can_read_failure_for_the_verified_output(failure):
    from yt_playlist.controllers.playback_observations import player_snapshot

    frame = dict(videoId='song', videoVerified=True, outputReady=False,
                 playbackFailure=failure, playbackId='a' * 32)
    snapshot = player_snapshot(frame)
    assert snapshot['playback_failure'] == failure
    for invalid in ({'videoVerified': False}, {'bindingConflict': True},
                    {'playbackFailure': 'buffering'}, {'playbackFailure': []}):
        assert 'playback_failure' not in player_snapshot({**frame, **invalid})
    bridge = Bridge()
    bridge.now_playing = snapshot
    bridge.now_playing_seen_at = time.monotonic()
    with TestClient(_app(bridge)) as client:
        assert client.get('/bridge/status').json()['now_playing']['playback_failure'] == failure
