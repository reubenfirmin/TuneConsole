"""Scheduled reclamation keeps progressing without holding recovery open."""
from pathlib import Path
from yt_playlist.core import sqlite as sqlite3
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from itertools import count
import threading
from types import SimpleNamespace

import pytest

from tests.legacy_recommendation_fixture_support import recommendations
from tests.file_custody_support import expire_file
from yt_playlist.core.recommendation_files import RecommendationFiles
from tests.test_mode_refresh_worker import scheduled
from yt_playlist.core import file_collection
from yt_playlist.repos import recommendation_outputs as outputs
from yt_playlist.core.activity import WorkClosing
from yt_playlist.rec import choice_evidence, group_roots, rec_worker
from yt_playlist.rec.worker_queue import Job


def expired_part(store, index=0):
    files = RecommendationFiles(outputs.directory(store.conn))
    encoded = outputs.encode('orphan', str(index), index)
    # Keep the parts in a single shard so interruption tests check one directory.
    filename, _, _ = files.publish_reserved(256 * (10000 + index), encoded, expected=files.describe(encoded))
    path = Path(filename)
    expire_file(path)
    return path


def test_interrupted_file_batch_syncs_its_prefix_and_resumes_accounting(recommendations, monkeypatch):
    store = recommendations
    root = outputs.directory(store.conn)
    stale = [expired_part(store, index) for index in range(3)]
    parent = stale[0].parent
    sizes = sum(path.stat().st_size for path in stale)
    synced = []
    sync = outputs._sync_directory

    def observe(directory):
        sync(directory)
        synced.append(directory)

    def stop_after_first_unlink():
        if any(not path.exists() for path in stale):
            raise WorkClosing('after the first unlink')

    collector = outputs.OrphanCollector(root)
    monkeypatch.setattr(outputs, '_sync_directory', observe)
    with monkeypatch.context() as interrupted:
        interrupted.setattr(outputs, 'check_cancellable_work', stop_after_first_unlink)
        with pytest.raises(WorkClosing):
            collector.step(store.conn)
    assert synced == [parent]
    assert sum(path.exists() for path in stale) == 2
    progress = collector.step(store.conn)
    assert progress.files == 3 and progress.byte_size == sizes
    assert not progress.pending and synced == [parent, parent]
    assert not any(path.exists() for path in stale)


def test_interrupted_file_writer_reservation_rolls_back_and_can_retry(recommendations):
    store = recommendations
    root = outputs.directory(store.conn)
    stale = expired_part(store)
    collector = outputs.OrphanCollector(root)
    interrupted = False

    def cancel():
        nonlocal interrupted
        if store.conn.in_transaction and not interrupted:
            interrupted = True
            return 1
        return 0

    try:
        store.conn.set_progress_handler(cancel, 1)
        with pytest.raises(sqlite3.OperationalError, match='interrupt'):
            collector.step(store.conn)
        assert interrupted and not store.conn.in_transaction
        assert stale.exists()
        store.conn.set_progress_handler(None, 0)
        assert collector.step(store.conn).files == 1
        assert not stale.exists()
        store.settings.set_setting('after-retention-cancellation', 'available')
    finally:
        store.conn.set_progress_handler(None, 0)
        collector.close()


def test_worker_retries_retirement_promptly_without_entering_storage_recovery(scheduled, monkeypatch):
    worker, targets = scheduled
    calls, now = [], [100]
    monkeypatch.setattr(rec_worker.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(choice_evidence, 'maintain_storage', lambda *args: pytest.fail('Entered activity recovery'))

    def maintain(store):
        assert not store.activity_paused
        calls.append(True)
        return {'pending': len(calls) == 1}

    monkeypatch.setattr(group_roots, 'maintain_retention', maintain)
    worker._poll_retention()
    worker._poll_retention()
    assert len(targets) == 1 and not worker.jobs.visible
    targets.pop()()
    assert worker.jobs.retry[Job.RETENTION].retry_at == 105
    now[0] = 104
    worker._poll_retention()
    assert not targets
    now[0] = 105
    worker._poll_retention()
    targets.pop()()
    # Healthy owners keep the original idle deadline while this owner retries.
    assert len(calls) == 2 and worker.jobs.retry[Job.RETENTION].retry_at == 400
    assert not worker.busy and not worker.jobs
