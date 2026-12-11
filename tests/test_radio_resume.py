"""Resume the saved app queue without waiting for or manufacturing output."""
from copy import deepcopy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.radio_session_support import (
    completed_radio_schema, completed_radio_store, completed_poc as poc, play,
    wait_for_preparation,
)
from yt_playlist.web.radio_session import PlaylistRadio
from yt_playlist.web.routes import radio_session


@pytest.mark.parametrize('reopen', [False, True])
def test_resume_returns_saved_occurrences_without_replaying_or_fake_presence(poc, reopen):
    controller, remote, frames, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    original = controller.session
    saved = controller.ctx.store.playlists.device_playlist(original.local_id)
    if reopen:
        controller._persist(original)
        controller = PlaylistRadio(controller.ctx)
        controller.ctx.radio = controller
        assert controller.join()['active']
        wait_for_preparation(controller)
    expected = controller.recordings.entries(controller.session, position=1)
    before = deepcopy((remote.playlists, remote.creations, remote.writes, frames))
    app = FastAPI()
    app.include_router(radio_session.build(controller.ctx))
    data = {'playlist_id': original.local_id, 'episode_id': original.episode_id, 'position': 1}
    with TestClient(app) as client:
        assert client.get('/radio/status').json()['active']
        result = client.post('/radio/resume', json=data).json()
        assert result['ok'] and result['entries'] == expected
        # The response supplies the existing app queue. Only the ordinary
        # player may dispatch it; neither this read nor a status poll sends Play.
        assert client.post('/radio/resume', json=data).json()['entries'] == expected
    assert controller.ctx.bridge.now_playing is None
    assert controller.ctx.store.playlists.device_playlist(original.local_id) == saved
    assert (remote.playlists, remote.creations, remote.writes, frames) == before
    assert controller.session.position == controller.session.furthest == 1


@pytest.mark.parametrize('invalid', ['playlist', 'episode', 'negative', 'future'])
def test_resume_rejects_a_different_owner_or_unreached_position(poc, invalid):
    controller, _, frames, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    session = controller.session
    target = [session.local_id, session.episode_id, 1]
    if invalid == 'playlist':
        target[0] += 1
    elif invalid == 'episode':
        target[1] = 'another-episode'
    elif invalid == 'negative':
        target[2] = -1
    else:
        target[2] = session.furthest + 1
    before = deepcopy((controller.ctx.store.playlists.device_playlist(session.local_id), frames))
    assert controller.recording_resume(*target) == {'ok': False}
    assert (controller.ctx.store.playlists.device_playlist(session.local_id), frames) == before


@pytest.mark.parametrize('reopen', [False, True])
def test_stop_fences_resume_even_when_output_reports_the_old_song(poc, reopen):
    controller, _, frames, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v1')
    session = controller.session
    assert controller.stop()['ok']
    controller.work.command(lambda: None)
    if reopen:
        controller = PlaylistRadio(controller.ctx)
        controller.ctx.radio = controller
    controller.ctx.bridge.observe_player({'video_id': 'v1', 'playlist_id': session.local_id,
                                         'paused': False, 'playback_id': 'late-output'})
    before = deepcopy(frames)
    assert controller.recording_resume(session.local_id, session.episode_id, 0) == {'ok': False}
    assert not controller.state()['active']
    assert frames == before


def test_resume_can_revisit_a_saved_position_without_rewinding_progress(poc):
    controller, *_ = poc
    assert controller.start()['ok']
    for video in ('v1', 'v2', 'v3'):
        play(controller, video)
    session = controller.session
    heard = deepcopy(session.heard)
    result = controller.recording_resume(session.local_id, session.episode_id, 0)
    assert result['ok']
    assert [entry['videoId'] for entry in result['entries']][:3] == ['v1', 'v2', 'v3']
    assert session.position == session.furthest == 2
    assert session.heard == heard
    # Reading a resume target is not the queue adopting it. A later explicit
    # rotation may revisit the slot while preserving the furthest saved point.
    first = result['entries'][0]
    assert controller.rotate_recording(session.episode_id, first['occurrenceId'])['changed']
    wait_for_preparation(controller)
    assert session.position == 0 and session.furthest == 2
    assert [track['video_id'] for track in session.heard] == ['v1', 'v2', 'v3', 'v1']
