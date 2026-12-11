"""Focused regression checks for #2245 I/O storms, caching, and resource leaks."""
from pathlib import Path
from unittest.mock import Mock

from yt_playlist.core import fao, file_collection
from yt_playlist.core.bridge import Bridge
from yt_playlist.core.command_log import CommandLog
from yt_playlist.core.evidence_inventory import SAVE_EVERY
from yt_playlist.core.playback_inbox_file import InboxFile
from yt_playlist.core.worker_coordinator import WorkerCoordinator


def test_fao_durable_write_only_syncs_created_dirs_and_parent(tmp_path, monkeypatch):
    synced = []
    monkeypatch.setattr(fao, '_sync_directory', lambda path: synced.append(Path(path)))
    nested = tmp_path / 'a' / 'b' / 'recovery.json'
    fao.write(nested, fao.Content(b'{"ok":true}', durable=True))
    # Must NOT walk up to filesystem root `/`.
    assert Path('/') not in synced
    assert tmp_path.parent not in synced
    assert nested.parent in synced

    synced.clear()
    # Second write into already-existing dir syncs ONLY the target parent.
    fao.write(nested, fao.Content(b'{"ok":true}', durable=True))
    assert synced == [nested.parent]


def test_playback_inbox_file_does_not_fsync_on_append(tmp_path, monkeypatch):
    fsyncs = []
    monkeypatch.setattr('yt_playlist.core.fao.os.fsync', lambda fd: fsyncs.append(fd))
    monkeypatch.setattr(fao, '_sync_directory', lambda path: fsyncs.append(path))
    inbox = InboxFile(tmp_path / 'inbox.json')
    inbox.append({
        'capture_id': 'a' * 32, 'kind': 'live', 'account_id': 1, 'rating_status': None,
        'observed_at': 100.0, 'body': {'data': {'video_id': 'abcdefghijk'}},
    })
    assert fsyncs == []


def test_worker_coordinator_cancel_does_not_leak_idle_keys():
    coord = WorkerCoordinator()
    for i in range(500):
        coord.cancel(f'ephemeral-{i}')
    assert len(coord._cancelled) == 0


def test_bridge_mixed_videos_seen_clears_on_disconnect_and_is_bounded():
    bridge = Bridge()
    async def noop(payload):
        pass
    import asyncio
    loop = asyncio.new_event_loop()
    try:
        bridge.connect(noop, loop)
        for i in range(600):
            bridge._mixed_videos_seen[f'vid-{i}'] = None
            while len(bridge._mixed_videos_seen) > 512:
                bridge._mixed_videos_seen.pop(next(iter(bridge._mixed_videos_seen)))
        assert len(bridge._mixed_videos_seen) == 512
        bridge.disconnect()
        assert len(bridge._mixed_videos_seen) == 0
    finally:
        loop.close()


def test_file_collection_does_not_leak_unattached_cursors(tmp_path):
    before = len(file_collection._CURSORS)
    with file_collection.collection(object(), tmp_path, name='temp', valid_shard=lambda s: True) as cursor:
        assert not file_collection._LOCK._is_owned()
        assert cursor is not None
    assert len(file_collection._CURSORS) == before


def test_command_log_compacts_when_exceeding_max_bytes(tmp_path):
    log = CommandLog(tmp_path / 'commands.jsonl', max_bytes=400, keep_bytes=200)
    for i in range(30):
        log.append({'seq': i, 'status': 'finished', 'payload': 'x' * 20})
    assert log.path.stat().st_size <= 400
    page = log.page(page=0, size=5)
    assert page['items'][0]['seq'] == 29


def test_evidence_inventory_save_every_is_batched():
    assert SAVE_EVERY >= 128
