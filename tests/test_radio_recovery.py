"""Restart recovers the application's queue, independently of provider output."""
from copy import deepcopy
import json
import subprocess
import sys
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.radio_session_support import (
    completed_poc as poc, completed_radio_schema, completed_radio_store, play,
    wait_for_preparation,
)
from yt_playlist.web.radio_session import PlaylistRadio
from yt_playlist.web.routes import radio_session


@pytest.mark.parametrize('presence', ['missing', 'other_playlist', 'paused', 'stale', 'disconnected', 'matching'])
def test_saved_session_rejoins_without_a_provider_playback_prerequisite(poc, presence):
    controller, remote, frames, *_ = poc
    with controller.launch_request('saved-launch') as launch:
        assert controller.start(launch=launch)['ok']
    play(controller, 'v1')
    play(controller, 'v2')
    original = controller.session
    controller._persist(original)
    saved = deepcopy(controller.ctx.store.playlists.device_playlist(original.local_id))
    bridge = controller.ctx.bridge
    if presence != 'missing':
        bridge.observe_player({'video_id': 'v2', 'playlist_ytm_id': 'PL_UNRELATED' if presence == 'other_playlist'
                               else 'PL_MIRROR_1', 'paused': presence == 'paused'})
    if presence == 'stale':
        bridge.now_playing_seen_at = time.monotonic() - 60
    if presence == 'disconnected':
        bridge._send = None
    before = deepcopy((remote.playlists, remote.creations, remote.writes, frames))
    restored = PlaylistRadio(controller.ctx)
    # The saved view is useful before a worker has rejoined. Neither read
    # adopts a native playlist or fabricates a browser playing event.
    state = restored.bootstrap()['state']
    assert state['active'] and state['episode_id'] == original.episode_id
    assert restored.join()['active']
    wait_for_preparation(restored)
    assert restored.session.local_id == original.local_id
    assert restored.session.position == restored.session.furthest == 1
    assert [track['key'] for track in restored.session.heard] == [track['key'] for track in original.heard]
    assert controller.ctx.store.playlists.device_playlist(original.local_id) == saved
    assert remote.creations == before[1]
    assert not any(frame.get('type') == 'navigate' for frame in frames[len(before[3]):])


@pytest.mark.parametrize('report', [
    {'video_id': 'v3', 'paused': False},
    {'video_id': 'v2', 'paused': True},
    {'video_id': 'v2', 'ended': True},
    {'video_id': 'v30', 'error': 'UNPLAYABLE'},
    {'video_id': 'unknown-video', 'playlist_ytm_id': 'OTHER', 'paused': False},
])
def test_provider_output_changes_do_not_rotate_refill_or_retry_the_app_queue(poc, report):
    controller, remote, frames, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v1')
    session = controller.session
    saved = deepcopy(controller.ctx.store.playlists.device_playlist(session.local_id))
    checkpoint = controller.persistence.load()
    before = deepcopy((remote.playlists, remote.creations, remote.writes, frames))
    controller.ctx.bridge.observe_player(report)
    for _ in range(2):
        assert controller.bootstrap()['state']['active']
        assert controller.join()['active']
        controller.work.command(lambda: None)
    assert session.position == session.furthest == 0
    assert [track['video_id'] for track in session.heard] == ['v1']
    assert controller.ctx.store.playlists.device_playlist(session.local_id) == saved
    assert controller.persistence.load() == checkpoint
    assert (remote.playlists, remote.creations, remote.writes, frames) == before
    assert controller.ctx.bridge.now_playing == report


def test_launch_prepares_saved_successors_and_streams_without_any_output_report(poc):
    controller, _, _, *_ = poc
    assert controller.start()['ok']
    wait_for_preparation(controller)
    state = controller.status()
    assert state['active'] and state['app_owned']
    assert len(state['tracks']) == 3
    assert len(state['directions']) == 4
    assert all(branch['tracks'] for branch in state['directions'])
    assert state['position'] == -1 and controller.session.heard == []
    assert controller.ctx.bridge.now_playing is None


def test_checkpoint_only_cancel_survives_late_output_and_a_separate_process(poc, tmp_path):
    from tests.prepared_fixture_support import capture_template
    from yt_playlist.composition.store import Store

    controller, remote, frames, *_ = poc
    launch_id = 'checkpoint-only-cancel'
    with controller.launch_request(launch_id) as launch:
        assert controller.start(launch=launch)['ok']
    wait_for_preparation(controller)
    initial, revision = controller.ctx.store.radio_checkpoints.load()
    before = deepcopy((remote.playlists, remote.creations, remote.writes, frames))
    restored = PlaylistRadio(controller.ctx)
    controller.ctx.radio = restored
    app = FastAPI()
    app.include_router(radio_session.build(controller.ctx))
    with TestClient(app) as client:
        assert client.post('/radio/stop', json={'launch_id': 'different-launch'}).json()['ok']
        controller.work.command(lambda: None)
        assert controller.ctx.store.radio_checkpoints.load() == (initial, revision)
        assert client.post('/radio/stop', json={'launch_id': launch_id}).json()['ok']
        controller.work.command(lambda: None)
        stopped, stopped_revision = controller.ctx.store.radio_checkpoints.load()
        assert stopped['stopped'] and stopped['phase'] == 'stopped'
        assert {key: value for key, value in stopped.items() if key not in {'phase', 'stopped', 'halted'}} == {
            key: value for key, value in initial.items() if key not in {'phase', 'stopped', 'halted'}}
        assert client.post('/radio/stop', json={'launch_id': launch_id}).json()['ok']
        controller.work.command(lambda: None)
        assert controller.ctx.store.radio_checkpoints.load() == (stopped, stopped_revision)
    controller.ctx.bridge.observe_player({'video_id': 'v1', 'paused': False})
    assert not restored.join()['active']
    assert not PlaylistRadio(controller.ctx).join()['active']
    assert (remote.playlists, remote.creations, remote.writes, frames) == before

    # A new process has no in-memory cancellation receipt. Its committed app
    # checkpoint alone must fence late reports and prevent any new command.
    database = tmp_path / 'cancelled-radio.db'
    template = capture_template(controller.ctx.store, None)
    target = Store(database)
    try:
        template.restore(target)
        target._bind_repositories()
    finally:
        target.conn.close()
    child = subprocess.run([sys.executable, '-c', r'''
import json, sys, time
from types import SimpleNamespace
from yt_playlist.composition.store import Store
from yt_playlist.web.radio_session import PlaylistRadio
store = Store.open_current(sys.argv[1])
radio = None
try:
    saved, revision = store.radio_checkpoints.load()
    bridge = SimpleNamespace(connected=True, now_playing={
        'video_id': saved['tracks'][0]['video_id'], 'paused': False}, now_playing_seen_at=time.monotonic())
    radio = PlaylistRadio(SimpleNamespace(store=store, bridge=bridge,
        client_provider=lambda: {}, now_fn=lambda: 1234.))
    def unexpected(*args, **kwargs):
        raise AssertionError('A cancelled checkpoint must not start workers or dispatch playback')
    radio._start_monitor = bridge.send_control = unexpected
    assert not radio.cancelled_launches
    state = radio.join()
    assert not state['active']
    assert radio.session is None or radio.session.stopped_by_user
    assert saved['stopped'] and saved['launch_id'] == sys.argv[2]
    assert store.radio_checkpoints.load() == (saved, revision)
    assert not list(store.conn.execute('PRAGMA foreign_key_check'))
    print(json.dumps({'active': state['active'], 'stopped': saved['stopped']}))
finally:
    if radio:
        radio.work.coordinator.shutdown()
        assert radio.work.coordinator.join(5)
    store.conn.close()
''', str(database), launch_id], capture_output=True, text=True, timeout=30)
    assert child.returncode == 0, child.stdout + child.stderr
    assert json.loads(child.stdout) == {'active': False, 'stopped': True}
