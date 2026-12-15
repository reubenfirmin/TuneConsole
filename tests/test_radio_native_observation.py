"""One-way queue commands never consult provider output or await a reply."""
from unittest.mock import Mock

import pytest

from yt_playlist.core.bridge import Bridge, BridgeError
from yt_playlist.controllers.youtube.playback import PlaybackRequest, QueueDelivery, YouTubePlayback


@pytest.fixture
def output_only(monkeypatch):
    bridge, frames = Bridge(), []
    monkeypatch.setattr(bridge, 'send_control',
                        lambda payload, **kwargs: frames.append((payload, kwargs)) or True)
    acknowledgements = Mock(side_effect=AssertionError('Queue command awaited extension completion'))
    monkeypatch.setattr(bridge, 'request_control_sync', acknowledgements)
    monkeypatch.setattr(bridge, 'request_control', acknowledgements)
    return bridge, YouTubePlayback(bridge), frames, acknowledgements


@pytest.mark.parametrize('require_seed', [True, False])
def test_newer_edit_during_publish_wins_and_is_delivered_once(output_only, require_seed):
    bridge, playback, frames, acknowledgements = output_only
    delivery = QueueDelivery(7, bridge.begin_playback_intent(), ('a', 'token'), lambda: True,
                             require_seed=require_seed)
    state = dict(provider_playlist_id='saved', local_revision='first')
    writes = []

    def publish(pid, clients):
        revision = state['local_revision']
        writes.append(revision)
        if revision == 'first':
            state['local_revision'] = 'second'
            playback.sync(delivery)
        return 'saved', revision

    playback.clients = dict
    playback.youtube = Mock(_store=None, mirror_state=lambda pid: dict(state), publish_membership=publish)
    playback.request = lambda pid, mirror, **kw: PlaybackRequest('saved', ('a', mirror['local_revision'], 'a'))
    playback.sync(delivery)
    playback.sync(delivery)
    assert writes == ['first', 'second']
    assert [frame['videoIds'] for frame, _ in frames] == [['a', 'second', 'a']]
    acknowledgements.assert_not_called()


def test_slow_projection_cannot_replace_a_newer_selection(output_only):
    bridge, playback, frames, _ = output_only
    delivery = QueueDelivery(7, bridge.begin_playback_intent(), None, lambda: True)

    def project(pid, mirror, **kwargs):
        if mirror == 'older':
            playback.send(delivery, 'newer')
        return PlaybackRequest('saved', ('seed', mirror))

    playback.request = project
    playback.send(delivery, 'older')
    assert [frame['videoIds'] for frame, _ in frames] == [['seed', 'newer']]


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
