"""Run the browser's playlist membership behavior without a provider account."""
from pathlib import Path
import shutil
import subprocess

import pytest

from tests.core.test_bridge import loop


def test_extension_owns_playlist_requirements():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is required for the extension harness')
    result = subprocess.run([node, '--test', 'tests/extension_playlist_requirements.cjs'],
                            cwd=Path(__file__).resolve().parents[1], capture_output=True,
                            text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_sdk_cancels_pending_membership_before_deleting_the_same_account_playlist():
    from yt_playlist.controllers.youtube.music import YouTubeMusicAccess

    operations = []

    class Browser:
        def send_control(self, frame):
            operations.append(('control', frame))

        def execute(self, method, url, body):
            operations.append(('request', body))
            assert method == 'POST' and '/playlist/delete' in url
            return 200, '{"status":"STATUS_SUCCEEDED"}'

    client = YouTubeMusicAccess.for_bridge('brand', Browser())
    requirement = {'recordingId': 1, 'videoId': 'one', 'videoIds': ['one']}
    assert client.ensure_playlist_items('PL', [requirement]) is None
    client.delete_playlist('PL')
    assert [kind for kind, _ in operations] == ['control', 'control', 'request']
    for _, command in operations[:2]:
        assert command['playlist'] == 'PL' and 'id' not in command
        assert command['context']['user'] == {'onBehalfOfUser': 'brand'}
    assert operations[0][1]['items'] == [requirement]
    assert operations[1][1]['items'] == []
    assert operations[2][1]['playlistId'] == 'PL'


@pytest.mark.parametrize('repeated', [False, True])
def test_normal_mirror_dispatch_has_no_provider_acknowledgement(store, loop, repeated):
    import asyncio
    import threading

    from tests.test_playlist_mirroring import MirrorClient, _playlist, _video, settle_mirror
    from yt_playlist.core.bridge import Bridge
    from yt_playlist.core.worker_coordinator import URGENT, WorkerCoordinator
    from yt_playlist.controllers.youtube.music import YouTubeMusicAccess
    from yt_playlist.repos import track_sources

    account = store.accounts.upsert_account('main', 'brand', True)
    original = ['one', 'one'] if repeated else ['one']
    playlist = _playlist(store, account, *original)
    provider = MirrorClient()
    assert settle_mirror(store.youtube, playlist, {account: provider}) == 'confirmed'
    two = _video(store, 'two')
    _video(store, 'alternate-two')
    with store.conn:
        track_sources.reassign(store.conn, 'alternate-two', two[1])
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append', added=[two])
    bridge, frames = Bridge(), []
    sent = threading.Event()
    release = asyncio.Event()

    async def send(frame):
        frames.append(frame)
        sent.set()
        await release.wait()  # No browser or YouTube reply is ever supplied.

    bridge.connect(send, loop)
    access = YouTubeMusicAccess.for_bridge('brand', bridge)

    class BrowserClient:
        get_playlist = provider.get_playlist
        ensure_playlist_items = access.ensure_playlist_items

    coordinator = WorkerCoordinator(store)
    try:
        result = coordinator.submit(lambda: store.youtube.reconcile_mirror(playlist, {account: BrowserClient()}))
        assert result.result(2) == 'pending_update'
        assert sent.wait(2)
        frame, = frames
        assert frame['type'] == 'ensure-playlist-items' and 'id' not in frame
        assert frame['context']['user'] == {'onBehalfOfUser': 'brand'}
        requirement = next(item for item in frame['items'] if item['recordingId'] == two[1])
        assert set(requirement['videoIds']) == {'two', 'alternate-two'}
        assert not bridge._pending

        def remove():
            saved = store.playlists.device_playlist(playlist)
            store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'remove',
                                                 occurrence=saved['entries'][-1]['id'])
        coordinator.submit(remove, priority=URGENT).result(2)
        assert [row['primary_video_id'] for row in store.playlists.device_playlist(playlist)['entries']] == original
    finally:
        loop.call_soon_threadsafe(release.set)
        bridge.disconnect()
        coordinator.shutdown()
        assert coordinator.join(2)


@pytest.mark.parametrize('repeated, missing_repeat', [(False, False), (True, False), (True, True)])
def test_known_source_presence_cannot_trigger_a_backend_add(store, monkeypatch, repeated, missing_repeat):
    from tests.test_playlist_mirroring import MirrorClient, _video
    from yt_playlist.repos import track_sources

    account = store.accounts.upsert_account('main', None, True)
    one, two = _video(store, 'one'), _video(store, 'two')
    _video(store, 'alternate-two')
    with store.conn:
        track_sources.reassign(store.conn, 'alternate-two', two[1])
    playlist = store.playlists.create_device_playlist('Songs',
        [one, one, two] if repeated else [one, two], account_id=account, generated=True)
    browser = MirrorClient()
    monkeypatch.setattr(browser, 'ensure_playlist_items', lambda identity, items, *, exact=False: None)
    assert store.youtube.reconcile_mirror(playlist, {account: browser}) == 'pending_update'
    expected = (['one', 'one'] if repeated else ['one']) + ['alternate-two']
    browser.add_playlist_items('PL_MIRROR_1', expected[1:] if missing_repeat else expected)
    writes = browser.writes
    additions = []
    add = browser.add_playlist_items

    def record_add(identity, videos, *, duplicates=False):
        additions.append((videos, duplicates))
        return add(identity, videos, duplicates=duplicates)

    monkeypatch.setattr(browser, 'add_playlist_items', record_add)
    assert store.youtube.reconcile_mirror(playlist, {account: browser}) == 'confirmed'
    assert additions == ([(['one'], True)] if missing_repeat else [])
    assert [row['videoId'] for row in browser.playlists['PL_MIRROR_1']['tracks']] == expected
    if not missing_repeat:
        assert browser.writes == writes
    writes = browser.writes
    assert store.youtube.reconcile_mirror(playlist, {account: browser}) == 'confirmed'
    assert browser.writes == writes
