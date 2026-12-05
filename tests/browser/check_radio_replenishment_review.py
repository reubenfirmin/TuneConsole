"""Distinguish a suppressed preparation fixture from a broken stream switch."""
import json
from pathlib import Path

import pytest

from tests.browser import test_radio_stream_queue_sync_browser as journey
from tests.browser.test_extension_lifecycle_browser import installed_bridge  # noqa: F401
from tests.browser.test_radio_stream_queue_sync_browser import stream_mirror  # noqa: F401

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('initial_refresh', [False, True], ids=['unchanged-start', 'refresh-before-selection'])
def test_stream_switch_with_normal_background_replenishment(installed_bridge, monkeypatch,
                                                           stream_mirror, pytestconfig, initial_refresh):
    radio = installed_bridge.app.state.ctx.radio
    events = []
    fill = radio.recordings.fill_forward

    def observe_fill(session, position):
        event = {'position': position, 'before': len(session.tracks)}
        events.append(event)
        try:
            return fill(session, position)
        finally:
            event['after'] = len(session.tracks)

    monkeypatch.setattr(radio.recordings, 'fill_forward', observe_fill)
    if initial_refresh:
        monkeypatch.setattr(journey, 'NATIVE_QUEUE', journey.NATIVE_QUEUE.replace(
            'fixture.nativeIds = __INITIAL_QUEUE__;',
            'fixture.nativeIds = __INITIAL_QUEUE__.slice(0, 1);'))

    class NormalPreparation:
        def setattr(self, target, name, value, *args, **kwargs):
            if target is radio.recordings and name == 'schedule_directions':
                # The control run retains the application's real preparation.
                # Every user action, publication hold and original assertion stays.
                events.append({'fixture_suppression_omitted': name})
                return
            monkeypatch.setattr(target, name, value, *args, **kwargs)

    try:
        journey.test_stream_switch_retains_audio_and_follows_the_selected_native_tail(
            installed_bridge, NormalPreparation(), False, True, False, False, 0, False,
            stream_mirror, pytestconfig)
    finally:
        session = radio.session
        report = {'initial_refresh': initial_refresh, 'events': events, 'position': session.position,
                  'heard': [track['video_id'] for track in session.heard],
                  'saved': [track['video_id'] for track in session.tracks],
                  'published': [track['videoId'] for track in stream_mirror.playlists['PL_MIRROR_1']['tracks']]}
        output = Path(pytestconfig.getoption('--output'))
        output.mkdir(parents=True, exist_ok=True)
        (output / 'replenishment-control.json').write_text(json.dumps(report, indent=2))
