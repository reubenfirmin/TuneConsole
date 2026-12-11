"""Research snapshots retain pending feedback and exact-once receipts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import threading

import pytest

from experiments.retained_copy import playback_feedback_backup
from tests.playback_feedback_support import event
from yt_playlist.core import fao, playback_inbox_file
from yt_playlist.composition import playback_feedback
from yt_playlist.composition.store import Store
from yt_playlist.composition.playback_inbox_composition import inbox_for_database


@pytest.fixture
def source(tmp_path):
    store = Store(tmp_path / 'source.db')
    store.init_schema()
    account = store.accounts.upsert_account('Main', None, True)
    store.tracks.upsert_track('song', 'Song', 'Artist', None, 180)
    yield store, account
    store.conn.close()


def readonly(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    return conn


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@pytest.mark.parametrize('compressed', [False, True])
def test_recovery_keeps_pending_feedback_and_receipts_without_source_files(source, tmp_path, monkeypatch, compressed):
    store, account = source
    queue = playback_feedback.inbox(store)
    interrupted_capture = playback_feedback.capture(store, 'player', account, event(10), 100)
    acknowledge = queue.acknowledge

    def interrupted(_capture):
        raise OSError('Controlled interruption after main receipt commit')

    monkeypatch.setattr(queue, 'acknowledge', interrupted)
    with pytest.raises(OSError, match='after main receipt commit'):
        playback_feedback.drain(store)
    monkeypatch.setattr(queue, 'acknowledge', acknowledge)
    rating_capture = playback_feedback.capture(store, 'rating', account, {'video_id': 'song', 'status': 'LIKE'}, 101)
    latest_capture = playback_feedback.capture(store, 'player', account, event(30), 102)
    assert queue.pending() == 3
    assert store.conn.execute('SELECT count(*) FROM player_events').fetchone()[0] == 1
    encoded = fao.read(queue.path).bytes
    age = replace(fao.read(queue.path).info, mtime_ns=1_000_000_000_000, ctime_ns=2_000_000_000_000)
    if compressed:
        fao.write(queue.path, fao.Content(encoded, metadata=age))
    else:
        queue.path.write_bytes(encoded)
        os.utime(queue.path, ns=(age.mtime_ns, age.mtime_ns))
    expected_age = fao.read(queue.path).info
    store.conn.close()
    original = digest(store._db_path), digest(queue.path)
    backup_path = tmp_path / 'snapshot.db'
    with closing(readonly(store._db_path)) as reader:
        with playback_feedback_backup.pinned(reader, backup_path) as manifest:
            with closing(sqlite3.connect(backup_path)) as backup:
                reader.backup(backup)
    assert (digest(store._db_path), digest(queue.path)) == original
    assert manifest
    databases = [tmp_path / 'restored.db', tmp_path / 'second-restore.db']
    for database in databases:
        with closing(readonly(backup_path)) as backup, closing(sqlite3.connect(database)) as target:
            backup.backup(target)
            playback_feedback_backup.restore(target, manifest)
    shutil.rmtree(queue.path.parent)
    for database in databases:
        candidate = Store(database)
        try:
            candidate.init_schema()
            pending = playback_feedback.inbox(candidate)
            assert pending.pending() == 3
            restored = fao.read(pending.path)
            assert restored.bytes == encoded
            assert (restored.info.mtime_ns, restored.info.ctime_ns) == (expected_age.mtime_ns, expected_age.ctime_ns)
            assert not database.with_name(database.name + '.playback-feedback.sqlite3').exists()
            assert playback_feedback.drain(candidate) == 3
            assert playback_feedback.drain(candidate) == 0
            events = candidate.conn.execute('SELECT kind, position FROM player_events ORDER BY at, id')
            assert [tuple(row) for row in events] == [('next', 10), ('confirmed_rating', None), ('next', 30)]
            assert candidate.tracks.item_rating(account, 'song')['status'] == 'LIKE'
            receipts = candidate.conn.execute('SELECT capture_id, kind FROM playback_feedback_receipts')
            assert dict(receipts) == {interrupted_capture: 'player', rating_capture: 'rating', latest_capture: 'player'}
        finally:
            candidate.conn.close()


def test_capture_and_replay_continue_after_backup_pins_main(source, tmp_path):
    store, account = source
    queue = playback_feedback.inbox(store)
    first = playback_feedback.capture(store, 'player', account, event(10), 100)
    destination = tmp_path / 'snapshot.db'
    with closing(readonly(store._db_path)) as reader:
        with playback_feedback_backup.pinned(reader, destination) as manifest:
            with ThreadPoolExecutor(1) as worker:
                # The large main backup has not started. Captures already have
                # their fence back, and replay may delete the source files.
                worker.submit(queue.capture, 'player', account, event(20), 101).result(timeout=2)
            assert playback_feedback.drain(store) == 2
            assert not queue.pending()
            assert playback_inbox_file.read(queue.path)['captures'] == []
            with closing(sqlite3.connect(destination)) as target:
                reader.backup(target)
                playback_feedback_backup.restore(target, manifest)
    candidate = Store(destination)
    try:
        candidate.init_schema()
        assert candidate.conn.execute('SELECT count(*) FROM player_events').fetchone()[0] == 0
        assert playback_feedback.inbox(candidate).next()['capture_id'] == first
        assert playback_feedback.drain(candidate) == 1
        assert candidate.conn.execute('SELECT position FROM player_events').fetchone()[0] == 10
        assert playback_feedback.drain(candidate) == 0
    finally:
        candidate.conn.close()


def test_independent_inboxes_share_the_snapshot_fence(source, tmp_path, monkeypatch):
    store, account = source
    queue = playback_feedback.inbox(store)
    playback_feedback.capture(store, 'player', account, event(10), 100)
    independent = inbox_for_database(store._db_path, None)
    attempted = threading.Event()
    copy = playback_feedback_backup._copy

    def capture():
        attempted.set()
        return independent.capture('player', account, event(20), 101)

    with ThreadPoolExecutor(1) as worker:
        pending = None

        def copying(reader, target):
            nonlocal pending
            pending = worker.submit(capture)
            assert attempted.wait(1)
            with pytest.raises(TimeoutError):
                pending.result(timeout=.1)
            return copy(reader, target)

        monkeypatch.setattr(playback_feedback_backup, '_copy', copying)
        with closing(readonly(store._db_path)) as reader:
            with playback_feedback_backup.pinned(reader, tmp_path / 'snapshot.db') as manifest:
                assert manifest is not None
                assert pending.result(timeout=2)
                assert queue.pending() == 2


def test_corrupt_pending_observation_prevents_a_successful_recovery(source, tmp_path):
    store, account = source
    playback_feedback.capture(store, 'player', account, event(10), 100)
    queue = playback_feedback.inbox(store)
    queue.path.write_bytes(b'corrupt')
    output = tmp_path / 'rejected'
    with pytest.raises(ValueError):
        with closing(readonly(store._db_path)) as reader:
            with playback_feedback_backup.pinned(reader, output):
                pytest.fail('Corrupt observation was accepted')
    assert not output.exists()
    assert queue.path.read_bytes() == b'corrupt'
    assert store.conn.execute('SELECT count(*) FROM playback_feedback_receipts').fetchone()[0] == 0
