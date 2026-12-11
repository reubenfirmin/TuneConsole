"""Identify background readers for their separate connection capacity."""
from contextlib import contextmanager
from contextvars import ContextVar

_BACKGROUND = ContextVar('tuneconsole_background_read', default=False)


def is_background_read():
    return _BACKGROUND.get()


@contextmanager
def background_reads():
    token = _BACKGROUND.set(True)
    try:
        yield
    finally:
        _BACKGROUND.reset(token)
