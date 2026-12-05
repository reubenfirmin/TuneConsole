"""The connection lock protects its owner, without request admission policy."""
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from yt_playlist.core.connection_lock import ConnectionLock


def test_reentrant_ownership_unwinds_after_an_exception():
    lock = ConnectionLock()
    with lock:
        with pytest.raises(ValueError), lock:
            assert lock.held_by_current_thread
            raise ValueError('controlled failure')
        assert lock.held_by_current_thread
    assert not lock.held_by_current_thread


def test_unsuccessful_acquisition_cannot_release_another_threads_ownership():
    lock = ConnectionLock()
    held, release = threading.Event(), threading.Event()

    def owner():
        with lock:
            held.set()
            assert release.wait(5)
            assert lock.held_by_current_thread

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(owner)
        try:
            assert held.wait(5)
            assert not lock.acquire(blocking=False)
            assert not lock.acquire(timeout=.01)
            assert not lock.held_by_current_thread
            with pytest.raises(RuntimeError):
                lock.release()
        finally:
            release.set()
        future.result(5)
    with lock:
        assert lock.held_by_current_thread
