"""Connection-local serialization; scheduling belongs to WorkerCoordinator."""
import threading

from yt_playlist.core.lock_diagnostics import LockWaitDiagnostics, database_lock_wait
from yt_playlist.core.read_role import is_background_read
from yt_playlist.core.work_errors import WorkBudgetExceeded


class ConnectionLock:
    def __init__(self):
        self._lock = threading.RLock()
        self._local = threading.local()
        self._diagnostics = LockWaitDiagnostics()

    @property
    def held_by_current_thread(self):
        return bool(getattr(self._local, 'depth', 0))

    def acquire(self, blocking=True, timeout=-1):
        acquired = database_lock_wait(self._lock.acquire, blocking, timeout,
                                      background=is_background_read(),
                                      diagnostics=self._diagnostics)
        if acquired:
            self._local.depth = getattr(self._local, 'depth', 0) + 1
        return acquired

    def release(self):
        self._lock.release()
        self._local.depth -= 1

    def __enter__(self):
        if not self.acquire():
            raise WorkBudgetExceeded('Database connection is busy')
        return self

    def __exit__(self, *_):
        self.release()
