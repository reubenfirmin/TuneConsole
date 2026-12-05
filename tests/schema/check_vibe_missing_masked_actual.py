"""Replay the installed worker's pending recording capture on a private library."""
from dataclasses import replace
import time

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.core.store import Store
from yt_playlist.rec.progressive import Budget, Preparation


def test_pending_recording_capture_completes_with_current_library():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')

    store = Store(path)
    try:
        store.init_schema()
        worker = Preparation(store, budget=replace(Budget(), batch=8))
        try:
            pending = store.prepared_content.pending(worker.batch)
            assert pending, 'The captured library has no pending recording batch'
            assert worker._start_capture(pending, time.time())
            assert not worker._capturing
        finally:
            worker.close()
    finally:
        store.conn.close()
