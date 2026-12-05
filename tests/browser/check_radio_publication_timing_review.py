"""Retain the observation timeline around the existing publication journey."""
import json
import time
from pathlib import Path

import pytest

from tests.browser import test_radio_stream_queue_sync_browser as journey
from tests.browser.test_extension_lifecycle_browser import installed_bridge  # noqa: F401
from tests.browser.test_radio_stream_queue_sync_browser import stream_mirror  # noqa: F401
from yt_playlist.web.radio_playback import RadioPlayback


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('installed_bridge', ['full_app'], indirect=True)
@pytest.mark.parametrize('initial_refresh', [False, True], ids=['unchanged-start', 'refresh-before-selection'])
def test_publication_refresh_timeline(installed_bridge, monkeypatch, stream_mirror, pytestconfig,
                                      initial_refresh):
    events = []
    observe = RadioPlayback.observe
    music_page = journey._music
    append = stream_mirror.add_playlist_items

    def observe_with_timeline(self, request):
        event = {'kind': 'observe', 'started': time.monotonic(),
                 'refresh': request.refresh, 'pending': request.publication_pending,
                 'ids': list(request.video_ids), 'hold': stream_mirror.hold,
                 'publication_entered': stream_mirror.reply.entered.is_set(),
                 'publication_released': stream_mirror.reply.released}
        events.append(event)
        try:
            result = observe(self, request)
            event.update(result={key: result.state.get(key)
                                 for key in ('refresh', 'playback_synced', 'savedIndex')})
            return result
        except Exception as error:
            event['error'] = repr(error)
            raise
        finally:
            event['finished'] = time.monotonic()

    def append_with_timeline(*args, **kwargs):
        events.append({'kind': 'append-start', 'at': time.monotonic(),
                       'hold': stream_mirror.hold, 'released': stream_mirror.reply.released})
        result = append(*args, **kwargs)
        events.append({'kind': 'append-finished', 'at': time.monotonic()})
        return result

    def music_with_timeline(*args, **kwargs):
        page = music_page(*args, **kwargs)
        page.on('console', lambda message: events.append({
            'kind': 'native-refresh', 'at': time.monotonic(), 'message': message.text})
            if message.text.startswith('REVIEW_REFRESH ') else None)
        return page

    monkeypatch.setattr(RadioPlayback, 'observe', observe_with_timeline)
    monkeypatch.setattr(stream_mirror, 'add_playlist_items', append_with_timeline)
    monkeypatch.setattr(journey, '_music', music_with_timeline)
    native_queue = journey.NATIVE_QUEUE
    if initial_refresh:
        # A legitimate refresh of the original saved tail must not be counted
        # as premature publication of the later replacement tail.
        native_queue = native_queue.replace('fixture.nativeIds = __INITIAL_QUEUE__;',
                                            'fixture.nativeIds = __INITIAL_QUEUE__.slice(0, 1);')
    monkeypatch.setattr(journey, 'NATIVE_QUEUE', native_queue.replace(
        'fixture.refreshCommands.push(command);',
        "console.log('REVIEW_REFRESH ' + JSON.stringify({command, current: fixture.videoId, "
        "before: fixture.refreshCommands.length, expected: window.__tcRadioSession.inspect().expected})); "
        'fixture.refreshCommands.push(command);'))
    try:
        # Execute the original journey and its original assertions unchanged.
        journey.test_stream_switch_retains_audio_and_follows_the_selected_native_tail(
            installed_bridge, monkeypatch, False, True, False, False, 0, False,
            stream_mirror, pytestconfig)
    finally:
        output = Path(pytestconfig.getoption('--output'))
        output.mkdir(parents=True, exist_ok=True)
        (output / 'publication-observation-timeline.json').write_text(json.dumps(events, indent=2))
