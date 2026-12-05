"""The card needs evidence of playback, including from store builds without replies."""
import asyncio
import json
import threading
import time

import pytest
from starlette.testclient import TestClient

from tests.web.test_bridge_route import _app
from yt_playlist.core.bridge import Bridge
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


@pytest.mark.parametrize('failure', ['media_decode', 'media_unsupported', 'youtube_unplayable'])
def test_explicit_failure_is_scoped_to_verified_player_and_exposed_to_startup(failure):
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
        assert client.get('/bridge/track-end').json()['playing']['playback_failure'] == failure


@pytest.mark.parametrize('reply,accepted', [
    ({'ok': True, 'videoId': 'song', 'position': 45}, True),
    ({'ok': True, 'videoId': 'other', 'position': 45}, False),
    ({'ok': False}, False),
    ({'ok': True, 'videoId': 'song'}, False),
])
def test_seek_requires_confirmation_for_the_selected_song_and_occurrence(reply, accepted):
    bridge = Bridge()
    client = TestClient(_app(bridge))
    with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        bridge.now_playing = {'video_id': 'song', 'paused': True,
                              'playlist_ytm_id': 'PL', 'queue_item': {'index': 3}}
        responses = []
        call = threading.Thread(target=lambda: responses.append(client.post(
            '/now-playing/seek?videoId=song&position=45')))
        call.start()
        frame = ws.receive_json()
        assert frame == {'id': frame['id'], 'type': 'playpause', 'action': 'seek',
                         'videoId': 'song', 'position': 45, 'playlist': 'PL', 'queueIndex': 3}
        assert call.is_alive()
        ws.send_json({'id': frame['id'], 'status': 200, 'body': json.dumps(reply)})
        call.join(timeout=3)
        assert not call.is_alive()
        assert responses[0].json()['ok'] is accepted
        assert bridge.now_playing['paused'] is True


@pytest.mark.parametrize('query', ['videoId=other&position=45', 'videoId=song&position=-1',
                                 'videoId=song&position=nan', 'videoId=song&position=inf'])
def test_seek_rejects_changed_songs_and_invalid_positions_without_sending(query):
    bridge = Bridge()
    bridge.now_playing = {'video_id': 'song', 'paused': False}
    client = TestClient(_app(bridge))
    assert client.post('/now-playing/seek?' + query).json()['ok'] is False
    assert bridge._pending == {}


@pytest.mark.parametrize("reply", [
    {"ok": True, "paused": True, "videoId": "song"},
    {"ok": False, "error": "Music control is unavailable"},
    {"ok": True, "paused": False, "videoId": "song"},
    {"ok": True, "paused": True, "videoId": "other"},
    {"ok": True},
    None,
])
def test_card_requires_matching_confirmed_state(reply):
    bridge = Bridge()
    client = TestClient(_app(bridge))
    with client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        bridge.now_playing = {"video_id": "song", "paused": False}
        responses = []
        call = threading.Thread(target=lambda: responses.append(client.post(
            "/now-playing/toggle?action=pause&videoId=song&confirm=true")))
        call.start()
        frame = ws.receive_json()
        assert frame == {"id": frame["id"], "type": "playpause", "action": "pause", "videoId": "song"}
        assert call.is_alive(), "local scheduling alone must not report success"
        ws.send_json({"id": frame["id"], "status": 200, "body": json.dumps(reply)})
        call.join(timeout=3)
        assert not call.is_alive()
        assert responses[0].json()["ok"] is (reply == {"ok": True, "paused": True, "videoId": "song"})
        assert bridge._pending == {}


@pytest.mark.parametrize("paused", [True, False])
@pytest.mark.parametrize("delayed_health", [False, True])
def test_store_build_without_reply_can_confirm_without_an_elapsed_clock(paused, delayed_health):
    bridge = Bridge()
    client = TestClient(_app(bridge))
    with client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        if not delayed_health:
            ws.send_json({"type": "sensor-health", "ytmTabs": 1})
        bridge.now_playing = {"video_id": "song", "paused": not paused, "position": None,
                              "playlist_ytm_id": "PL", "queue_item": {"index": 7}}
        bridge.now_playing_seen_at = time.monotonic()
        responses = []
        action = "pause" if paused else "play"
        occurrence = "" if paused else "&playlist=PL&queueIndex=7"
        call = threading.Thread(target=lambda: responses.append(client.post(
            f"/now-playing/toggle?action={action}&videoId=song&confirm=true{occurrence}")))
        call.start()
        frame = ws.receive_json()
        assert frame["type"] == "playpause" and frame["action"] == action
        # A legacy store worker executes but never acknowledges this frame.
        heartbeat = {"type": "now-heartbeat", "title": "Song", "videoId": "song",
                     "paused": paused, "position": None, "playlist": "PL"}
        if not paused:
            assert (frame["playlist"], frame["queueIndex"]) == ("PL", 7)
            ws.send_json({**heartbeat, "queueItem": {"videoId": "song", "playlist": "PL", "index": 8}})
            time.sleep(.15)
            assert call.is_alive(), "a different occurrence cannot confirm Play"
        ws.send_json({**heartbeat, "queueItem": {"videoId": "song", "playlist": "PL", "index": 7}})
        if delayed_health:
            time.sleep(.15)
            assert call.is_alive(), "unknown capability cannot use the legacy heartbeat fallback"
            ws.send_json({"type": "sensor-health", "ytmTabs": 1})
        call.join(timeout=3)
        assert not call.is_alive()
        assert responses[0].json() == {"ok": True, "paused": paused}
        assert bridge._pending == {}, "cancel the obsolete acknowledgement wait without replay"


@pytest.mark.parametrize("reported", [False, True])
def test_current_or_unknown_worker_cannot_bypass_native_confirmation_with_a_heartbeat(reported):
    bridge = Bridge()
    client = TestClient(_app(bridge))
    with client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}) as ws:
        if reported:
            ws.send_json({"type": "sensor-health", "playbackConfirmation": True})
            deadline = time.monotonic() + 2
            while bridge.playback_confirmation is not True and time.monotonic() < deadline:
                time.sleep(.01)
            assert bridge.playback_confirmation is True
        else:
            assert bridge.playback_confirmation is None
        bridge.now_playing = {"video_id": "song", "paused": True}
        responses = []
        call = threading.Thread(target=lambda: responses.append(client.post(
            "/now-playing/toggle?action=play&videoId=song&confirm=true")))
        call.start()
        frame = ws.receive_json()
        ws.send_json({"type": "now-heartbeat", "title": "Song", "videoId": "song",
                      "paused": False, "position": 0})
        time.sleep(.15)
        assert call.is_alive(), "a current or unknown worker must confirm real playback, including readiness"
        ws.send_json({"id": frame["id"], "status": 200, "body": json.dumps(
            {"ok": False, "error": "Playback is stalled"})})
        call.join(timeout=3)
        assert not call.is_alive()
        assert responses[0].json() == {"ok": False, "error": "Playback is stalled", "control_rejected": True}
    assert bridge.playback_confirmation is None


def test_stale_state_cannot_turn_uncertain_delivery_into_success(monkeypatch):
    bridge = Bridge()
    client = TestClient(_app(bridge))

    async def uncertain(*args, **kwargs):
        await asyncio.sleep(.15)
        raise RuntimeError("lost reply")

    monkeypatch.setattr(bridge, "request_control", uncertain)
    with client.websocket_connect("/bridge/ws", headers={"origin": EXTENSION_ORIGIN}):
        bridge.now_playing = {"video_id": "song", "paused": True}
        bridge.now_playing_seen_at = time.monotonic() - 1
        result = client.post("/now-playing/toggle?action=pause&videoId=song&confirm=true").json()
        assert result["ok"] is False


@pytest.mark.parametrize('confirmed', [True, False])
def test_resume_verification_survives_older_worker_heartbeats(confirmed):
    bridge = Bridge()
    client = TestClient(_app(bridge))
    with client.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        ws.send_json({'type': 'sensor-health', 'playbackConfirmation': True})
        deadline = time.monotonic() + 2
        while bridge.playback_confirmation is not True and time.monotonic() < deadline:
            time.sleep(.01)
        bridge.now_playing = {'video_id': 'song', 'paused': True}
        responses = []
        call = threading.Thread(target=lambda: responses.append(client.post(
            '/now-playing/toggle?action=play&videoId=song&confirm=true')))
        call.start()
        frame = ws.receive_json()
        # The installed worker can report an advancing clock without relaying
        # the receiver's resumeUnverified field. It is still awaiting proof.
        ws.send_json({'type': 'now-heartbeat', 'title': 'Song', 'videoId': 'song',
                      'paused': False, 'position': 12, 'outputReady': True, 'videoVerified': True})
        deadline = time.monotonic() + 2
        while (bridge.now_playing or {}).get('position') != 12 and time.monotonic() < deadline:
            time.sleep(.01)
        assert bridge.now_playing['resume_unverified'] is True
        ws.send_json({'id': frame['id'], 'status': 200, 'body': json.dumps({
            'ok': confirmed, 'paused': False, 'videoId': 'song'})})
        call.join(timeout=3)
        assert not call.is_alive()
        assert responses[0].json()['ok'] is confirmed
        assert bridge.now_playing['resume_unverified'] is (not confirmed)
        assert bridge.resumable_player['resume_unverified'] is (not confirmed)


@pytest.mark.parametrize('change', [
    {'videoId': 'other'}, {'playbackId': 'b' * 32}, {'playlist': 'OTHER'},
    {'queueItem': {'videoId': 'song', 'playlist': 'PL', 'index': 8}},
    {'resumeUnverified': False},
])
def test_resume_verification_does_not_leak_into_another_output(change):
    from yt_playlist.controllers.playback_observations import player_snapshot

    before = {'video_id': 'song', 'playback_id': 'a' * 32, 'playlist_ytm_id': 'PL',
              'queue_item': {'index': 7}, 'resume_unverified': True}
    frame = {'videoId': 'song', 'playbackId': 'a' * 32, 'playlist': 'PL',
             'queueItem': {'videoId': 'song', 'playlist': 'PL', 'index': 7}, **change}
    assert player_snapshot(frame, before)['resume_unverified'] is False


@pytest.mark.parametrize("query", [
    "action=pause&videoId=other", "action=pause", "action=toggle&videoId=song",
])
def test_confirmation_rejects_stale_or_ambiguous_controls(query):
    bridge = Bridge()
    client = TestClient(_app(bridge))
    bridge.now_playing = {"video_id": "song", "paused": False}
    assert client.post(f"/now-playing/toggle?{query}&confirm=true").json()["ok"] is False
    assert bridge._pending == {}
