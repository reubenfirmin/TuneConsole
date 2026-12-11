"""Protect pending album responses while evidence files are collected."""
from contextlib import contextmanager
import time

from .activity import WorkBudgetExceeded, check_cancellable_work
from .evidence_ledger import _mkdir, root_for_database
from .fao import _try_file_lock


@contextmanager
def fence(store, *, exclusive=True, wait_seconds=1):
    """Exclude final evidence retirement without waiting under the connection lock.

    Captures share this fence and serialize their writes through SQLite. The
    collector takes it exclusively for its final pin check and deletion.
    """
    directory = root_for_database(store._db_path, store._evidence_key)
    _mkdir(directory)
    deadline = time.monotonic() + wait_seconds
    with (directory / '.album-feedback.lock').open('a+b') as stream:
        while True:
            check_cancellable_work()
            unlock = _try_file_lock(stream, exclusive=exclusive)
            if unlock is not None:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0 or store._lock.held_by_current_thread:
                raise WorkBudgetExceeded('Album feedback capture is busy')
            time.sleep(min(.01, remaining))
        try:
            yield
        finally:
            unlock()
