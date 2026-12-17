"""Cooperative work cancellation and wall-clock budgets, independent of the coordinator."""
from yt_playlist.core import sqlite as sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable

from yt_playlist.core.work_errors import WorkBudgetExceeded
from yt_playlist.util.retry import NonRetryableError

_CURRENT_WORK = ContextVar("tuneconsole_activity", default=None)
_CANCELLATION = ContextVar("tuneconsole_cancellation", default=None)
_DEADLINE = ContextVar("tuneconsole_work_deadline", default=None)


class WorkClosing(NonRetryableError):
    pass


@dataclass
class _CancellationState:
    should_stop: Callable[[], bool]
    stop_on_shutdown: bool = True
    interrupted: bool = False


def check_stopping():
    """Cooperative boundary for read-only work; admitted mutations still drain normally."""
    current = _CURRENT_WORK.get()
    cancellation = _CANCELLATION.get()

    def stopped():
        return ((current is not None and current[0].closing_reason == "shutdown"
                 and (cancellation is None or cancellation.stop_on_shutdown))
                or (cancellation is not None and cancellation.should_stop()))

    deadline = _DEADLINE.get()
    if stopped():
        raise WorkClosing("TuneConsole is shutting down; background work stopped.")
    if deadline is not None and time.monotonic() >= deadline:
        raise WorkBudgetExceeded("This operation exceeded its time limit. Please try again.")


@contextmanager
def cancellable_work(should_stop, *, stop_on_shutdown=True):
    """Allow disposable background calculations to stop, including inside SQLite.

    Cancellation is local to this thread/context. Other admitted work, especially
    remote mutations and their local bookkeeping, keeps draining normally.
    """
    token = _CANCELLATION.set(_CancellationState(should_stop, stop_on_shutdown))
    try:
        check_stopping()
        try:
            yield
        except sqlite3.OperationalError:
            check_stopping()
            raise
        check_stopping()
    finally:
        _CANCELLATION.reset(token)


def check_cancellable_work():
    if _CANCELLATION.get() is not None:
        check_stopping()


@contextmanager
def work_budget(seconds):
    """Bound an entire disposable calculation, including its SQLite setup queries."""
    previous = _CANCELLATION.get()
    deadline = time.monotonic() + seconds
    parent_deadline = _DEADLINE.get()
    token = _DEADLINE.set(min(parent_deadline, deadline) if parent_deadline is not None else deadline)
    try:
        # A budget bounds reads used by admitted mutations too. It must not turn
        # their bookkeeping into disposable shutdown work. Explicit cancellation
        # scopes keep their original shutdown behavior through nested budgets.
        with cancellable_work(previous.should_stop if previous else lambda: False,
                              stop_on_shutdown=previous.stop_on_shutdown if previous else False):
            yield
    finally:
        _DEADLINE.reset(token)


def interrupt_query():
    """SQLite progress callback: interrupt only the current cancellable calculation.

    Fire once per scope so transaction cleanup can execute after interruption.
    Further repository calls encounter check_cancellable_work before executing SQL.
    """
    cancellation = _CANCELLATION.get()
    if cancellation is not None and not cancellation.interrupted:
        try:
            check_stopping()
        except (WorkClosing, WorkBudgetExceeded):
            cancellation.interrupted = True
            return 1
    return 0
