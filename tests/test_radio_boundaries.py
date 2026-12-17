"""Lifecycle and durable queue boundaries for app-owned On Air sessions."""
from copy import deepcopy
import threading

import pytest

from tests.radio_session_support import (
    completed_poc as poc, completed_radio_schema, completed_radio_store, play,
    wait_for_preparation,
)
from yt_playlist.core.music_api_contract import TrackSelection
from yt_playlist.web.radio_persistence import decode
from yt_playlist.web.radio_session import PlaylistRadio
from yt_playlist.web.radio_state import Phase, Session


def test_lifecycle_rejects_restarting_a_stopped_session():
    session = Session(None, 'Radio', phase=Phase.PLAYING)
    session.request_stop()
    session.move(Phase.STOPPED)
    session.settle()
    assert session.stopped_by_user and session.stop.is_set()
    with pytest.raises(ValueError, match='Illegal radio transition'):
        session.move(Phase.PLAYING)


@pytest.mark.parametrize('version', [1, 9000])
def test_checkpoint_rejects_unsupported_version(version):
    with pytest.raises(ValueError, match='Unsupported'):
        decode({'version': version})


def test_restart_reconciles_a_saved_append_whose_checkpoint_was_interrupted(poc):
    controller, remote, frames, _, pool = poc
    assert controller.start()['ok']
    play(controller, 'v1')
    play(controller, 'v2')
    session = controller.session
    checkpoint = controller.persistence.load()
    # Save an ordinary playlist append without its following Radio checkpoint,
    # as can happen when the process exits between the two short publications.
    track = pool[4]
    assert controller.recordings.music().add_recording(session.local_id,
        TrackSelection(track_id=track['recording_id']))['added']
    saved = controller.ctx.store.playlists.device_playlist(session.local_id)
    assert len(saved['entries']) == len(checkpoint['tracks']) + 1
    before = deepcopy((remote.creations, frames))
    restored = PlaylistRadio(controller.ctx)
    assert restored.join()['active']
    wait_for_preparation(restored)
    assert [track['key'] for track in restored.session.tracks] == [row['identity_key'] for row in saved['entries']]
    assert [entry['occurrenceId'] for entry in restored.recordings.entries(restored.session)] == [
        row['id'] for row in saved['entries']]
    assert restored.session.position == restored.session.furthest == 1
    assert remote.creations == before[0]
    assert not any(frame.get('type') == 'navigate' for frame in frames[len(before[1]):])


def test_stop_while_a_refill_is_running_cannot_publish_or_reactivate_it(poc, monkeypatch):
    controller, _, frames, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v1')
    session = controller.session
    entered, release = threading.Event(), threading.Event()
    fill = controller.queue.fill_forward

    def blocked(current, position):
        entered.set()
        assert release.wait(5), 'The test did not release the reader refill'
        return fill(current, position)

    monkeypatch.setattr(controller.queue, 'fill_forward', blocked)
    entries = controller.recordings.entries(session)
    assert controller.rotate_recording(session.episode_id, entries[1]['occurrenceId'])['changed']
    try:
        assert entered.wait(2), 'The queue refill did not start'
        saved = deepcopy(controller.ctx.store.playlists.device_playlist(session.local_id))
        before = deepcopy(frames)
        assert controller.stop()['ok']
        assert session.stop.is_set() and not controller.status()['active']
    finally:
        release.set()
    wait_for_preparation(controller)
    assert controller.ctx.store.playlists.device_playlist(session.local_id) == saved
    assert frames == [*before, {'type': 'radio-session', 'stop': True}]
    assert controller.persistence.load()['stopped']


def test_restart_keeps_an_explicitly_stopped_session_stopped(poc):
    controller, remote, frames, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v1')
    assert controller.stop()['ok']
    controller.work.command(lambda: None)
    saved = controller.persistence.load()
    before = deepcopy((remote.playlists, remote.creations, remote.writes, frames))
    restored = PlaylistRadio(controller.ctx)
    assert not restored.bootstrap()['state']['active']
    assert not restored.join()['active']
    assert restored.session is None or restored.session.stopped_by_user
    assert restored.persistence.load() == saved
    assert (remote.playlists, remote.creations, remote.writes, frames) == before


def test_old_launch_stop_does_not_cancel_a_new_admission(poc):
    controller, *_ = poc
    with controller.launch_request('old-launch') as launch:
        assert controller.start(launch=launch)['ok']
    wait_for_preparation(controller)
    deferred = PlaylistRadio(controller.ctx)
    with deferred.launch_request('new-launch') as pending:
        assert deferred.stop(launch_id='old-launch')['ok']
        assert not pending.cancelled.is_set()
        deferred.work.command(lambda: None)
        assert not deferred.join()['active']
        assert not pending.cancelled.is_set()
    assert deferred.persistence.load()['stopped']
