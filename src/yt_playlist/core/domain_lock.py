"""Short live-state locks which must never contain a coordinator handoff.

Use these for state shared with the player/HTTP threads. Network acquisition
belongs outside the lock; validate the concrete destination again on return.
An RLock would otherwise allow a nested urgent command to silently change the
paused operation's state. A plain Lock would deadlock that same command.
"""
from contextvars import ContextVar
from contextlib import contextmanager
import threading

_HELD = ContextVar('tuneconsole_domain_locks', default=())


def require_unlocked():
    if held := _HELD.get():
        raise RuntimeError('Cannot hand off while holding domain lock: ' + held[-1])


@contextmanager
def domain_claim(name):
    """Track an OS-owned domain claim at the same handoff boundary."""
    token = _HELD.set((*_HELD.get(), name))
    try:
        yield
    finally:
        _HELD.reset(token)


class DomainLock:
    def __init__(self, name, *, reentrant=False):
        self.name = name
        self._lock = threading.RLock() if reentrant else threading.Lock()

    def acquire(self, blocking=True, timeout=-1):
        acquired = self._lock.acquire(blocking, timeout)
        if acquired:
            _HELD.set((*_HELD.get(), self.name))
        return acquired

    def release(self):
        self._lock.release()
        held = list(_HELD.get())
        held.remove(self.name)
        _HELD.set(tuple(held))

    def locked(self):
        return self._lock.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_):
        self.release()
