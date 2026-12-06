"""Delayed provider replies through the ordinary mirror and Radio callers."""
import json
import threading

from tests.core.test_bridge import loop
from tests.test_playlist_mirroring import MirrorClient, _playlist, _video, settle_mirror
from tests.radio_session_support import poc, play
from yt_playlist.core.bridge import Bridge
from yt_playlist.core.worker_coordinator import URGENT, WorkerCoordinator
from yt_playlist.integrations.youtube_music import YouTubeMusicIAO


def test_mirror_read_handoff_keeps_new_user_order(store, loop):
    bridge, frames = Bridge(), []
    sent = threading.Event()
    coordinator = WorkerCoordinator(store)

    async def send(frame):
        frames.append(frame)
        sent.set()

    bridge.connect(send, loop)
    access = YouTubeMusicIAO(bridge, min_interval=0)

    class DelayedMirror(MirrorClient):
        delay = False

        def get_playlist(self, *args, **kwargs):
            detail = super().get_playlist(*args, **kwargs)
            if self.delay:
                self.delay = False
                access.request('POST', 'https://music.youtube.com/youtubei/v1/browse', {})
            return detail

    client = DelayedMirror()
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one')
    clients = {account: client}
    assert settle_mirror(store.playlists, playlist, clients) == 'confirmed'
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append', added=[_video(store, 'two')])
    client.delay = True
    waiting = coordinator.submit(lambda: store.playlists.reconcile_mirror(playlist, clients))
    try:
        assert sent.wait(2)

        def urgent_edit():
            saved = store.playlists.device_playlist(playlist)
            store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                                                 occurrence=saved['entries'][-1]['id'])
            saved = store.playlists.device_playlist(playlist)
            store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append',
                                                 added=[_video(store, 'three')])
            assert store.playlists.reconcile_mirror(playlist, clients) == 'pending_update'

        coordinator.submit(urgent_edit, priority=URGENT).result(2)
        assert not waiting.done() and len(frames) == 1
        bridge.resolve(frames[0]['id'], 200, '{}')
        assert waiting.result(2) in {'changed', 'pending_update'}
        state = store.playlists.mirror_state(playlist)
        remote = state['provider_playlist_id']
        assert [track['videoId'] for track in client.playlists[remote]['tracks']] == ['one']
        outcome = coordinator.submit(lambda: settle_mirror(store.playlists, playlist, clients)).result(2)
        assert outcome == 'confirmed'
        assert [track['videoId'] for track in client.playlists[remote]['tracks']] == ['one', 'three']
        assert len(frames) == 1
    finally:
        bridge.disconnect()
        coordinator.shutdown()
        assert coordinator.join(2)


def test_radio_monitor_hands_off_browser_wait_and_does_not_revive_stopped_session(poc, loop, monkeypatch):
    controller, _, _, workers, _ = poc
    controller.start()
    play(controller, 'v2')
    session = controller.session
    bridge, frames = Bridge(), []
    sent = threading.Event()

    async def send(frame):
        frames.append(frame)
        sent.set()

    bridge.connect(send, loop)
    monkeypatch.setattr(controller.ctx.bridge, 'request_control_sync', bridge.request_control_sync)
    turn = next(args[0] for args, options in workers if options['name'].startswith('radio-session-'))
    turn()  # First scheduled turn yields its observation delay.
    coordinator = controller.work.coordinator
    coordinator.writer = controller.ctx.store
    waiting = coordinator.submit(turn)
    try:
        assert sent.wait(2)
        coordinator.submit(controller.stop, priority=URGENT).result(2)
        assert session.stop.is_set() and not waiting.done()
        previous = session.browser
        bridge.resolve(frames[0]['id'], 200, json.dumps({'ok': True, 'player': {
            'playlist_ytm_id': session.playlist, 'video_id': 'v3', 'paused': False}}))
        waiting.result(2)
        assert session.browser is previous and session.stopped_by_user
        assert len(frames) == 1
    finally:
        bridge.disconnect()
