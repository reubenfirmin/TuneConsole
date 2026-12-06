"""One-way queue commands never consult provider output or await a reply."""
from unittest.mock import Mock

import pytest

from yt_playlist.core.bridge import Bridge, BridgeError
from yt_playlist.web.radio_playback import PlaybackRequest, RadioPlayback


@pytest.fixture
def output_only(monkeypatch):
    bridge, frames = Bridge(), []
    monkeypatch.setattr(bridge, 'send_control',
                        lambda payload, **kwargs: frames.append((payload, kwargs)) or True)
    acknowledgements = Mock(side_effect=AssertionError('Queue command awaited extension completion'))
    monkeypatch.setattr(bridge, 'request_control_sync', acknowledgements)
    monkeypatch.setattr(bridge, 'request_control', acknowledgements)
    return bridge, RadioPlayback(bridge), frames, acknowledgements


def test_queue_dispatch_preserves_seed_and_source_boundaries_without_feedback(output_only):
    bridge, playback, frames, acknowledgements = output_only
    request = PlaybackRequest('saved', ('current', 'next', 'later'), refresh=True,
        advance_from=((0, 1), 'account'), local_after=(1,), seed_playback=('current', 'a' * 32))
    intent = bridge.begin_playback_intent()
    assert playback.dispatch(request, intent=intent)
    assert frames == [({'type': 'radio-session', 'playlist': 'saved',
        'videoIds': ['current', 'next', 'later'], 'refresh': True,
        'seedPlayback': {'videoId': 'current', 'playbackId': 'a' * 32},
        'advanceFrom': {'indices': [0, 1], 'brandId': 'account', 'localAfter': [1]}},
        {'intent': intent})]
    acknowledgements.assert_not_called()
    assert bridge.now_playing is None and bridge._pending == {}


@pytest.mark.parametrize('presence', [None,
    {'video_id': 'current', 'paused': True},
    {'video_id': 'elsewhere', 'playlist_ytm_id': 'unrelated', 'brand_id': 'other-account'}])
def test_player_presentation_never_authorizes_queue_dispatch(output_only, presence):
    bridge, playback, frames, acknowledgements = output_only
    bridge.now_playing = presence
    bridge.now_playing_seen_at = 0
    assert playback.dispatch(PlaybackRequest('saved', ('current', 'next')))
    assert len(frames) == 1 and frames[0][0]['videoIds'] == ['current', 'next']
    acknowledgements.assert_not_called()
    assert bridge._pending == {}


def test_disconnected_delivery_returns_without_completion_or_replay(output_only, monkeypatch):
    bridge, playback, frames, acknowledgements = output_only
    delivery = Mock(side_effect=BridgeError('Companion disconnected'))
    monkeypatch.setattr(bridge, 'send_control', delivery)
    assert not playback.dispatch(PlaybackRequest('saved', ('current', 'next')))
    delivery.assert_called_once()
    acknowledgements.assert_not_called()
    assert frames == [] and bridge._pending == {}
