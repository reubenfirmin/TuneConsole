"""Controlled playback clocks and repeat evidence. No library or player required."""

from contextlib import nullcontext
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from yt_playlist.controllers.choice_evidence import response_record
from yt_playlist.controllers.playback_choices import PlaybackChoices
from yt_playlist.rec import choice_attribution
from yt_playlist.web import radio_launch, radio_listening
from yt_playlist.web.radio_state import LaunchAdmission
from .recommendation_outcomes import returns


def test_repeat_needs_its_own_choice_and_enough_followup():
    first = dict(id=1, played_at=2, account_id=1, recording_id=42, video_id='a')
    plays = [first, dict(first, id=2, account_id=2, played_at=3),
             dict(first, id=3, played_at=8, video_id='b')]
    facts = {'3': dict(generated=0)}
    links = {1: (dict(menu='old', episode='old'), dict(start=True))}
    assert returns(plays, links, facts, 11, 10) == dict(insufficient_followup=1)
    assert returns(plays, links, facts, 12, 6) == dict(eligible=1)
    assert returns(plays, links, facts, 12, 10) == dict(eligible=1, repeated=1, outside_generated=1)
    choice = dict(menu='new', episode='new', intent='seed', option='b', at=7, position=3)
    links[3] = choice, dict(start=True)
    assert returns(plays, links, facts, 12, 10)['explicit_new_seed'] == 1
    choice['episode'] = 'old'
    assert returns(plays, links, facts, 12, 10)['explicit_new_seed'] == 0


@pytest.mark.parametrize('published', [11, 15])
def test_seed_attribution_with_delayed_publication(monkeypatch, published):
    """Reproduce the ordering at the launch, response and attribution boundaries."""
    offer = dict(id='menu', format='radio', at=1, options=[dict(id='seed')])
    events = []

    def record(identity, kind, at, *, option_id, details, action_id=None):
        assert identity == offer['id']
        events.append(response_record(offer, kind, at, option_id=option_id, action_id=action_id,
                                      visible=[], details=details))

    monkeypatch.setattr(radio_listening.choice_evidence, 'safe_respond',
                        lambda store, *args, **kw: record(*args, **kw))
    radio = Mock(session=None, lock=RLock(), cancelled_launches={}, launch_requests={}, launch_receipts={})
    radio.ctx.background_jobs = None
    radio.ctx.now_fn.side_effect = [10, published]
    radio.seed_menu_is_stale.return_value = False
    radio.status.return_value = {}
    radio._launch_operation.return_value = nullcontext()
    radio.listening = radio_listening.RadioListening(None, None, radio.lock, radio.ctx.now_fn)
    radio._publish_recording_start.side_effect = lambda *args, **kw: radio_launch.publish_recording_start(
        radio, *args, **kw, used_seed_menu_setting='last_menu')
    session = SimpleNamespace(episode_id='episode', choices={'track': dict(menu_id='menu', option_id='seed')},
                              journal=[{}], monitoring=True)
    radio.recordings.start.return_value = session
    with radio_launch.launch_request_context(radio) as launch:
        assert isinstance(launch, LaunchAdmission)
        assert radio_launch.start_radio(radio, 'seed', menu_id='menu', intent=1, launch=launch)['ok']
    assert session.journal[0]['at'] == 10
    player = PlaybackChoices(Mock(), paused=lambda: False, opportunity=lambda _: offer, respond=record,
                             horizon=lambda: 3600, propagate_errors=True)
    # The playback report arrives after publication but carries its actual onset time.
    player.started(1, 'list', 'seed', 'menu', 'seed', 12, ids=('start', 'heard'),
                   details=dict(choice_action_id='menu:choice:seed', episode_id='episode'))
    decision, = choice_attribution.actions({'menu': offer}, events, 3600)
    assert decision['choice']['at'] == 10
    assert decision['choice']['observed_at'] == published
    assert any(e['kind'] == 'start' for e in decision['outcomes'])
