"""Bounded SQLite transaction admission on the coordinator-owned connection.

The connection lock protects transaction ownership; it does not schedule workers
or gate HTTP readers. Requests use their own query-only connections. Do not add
foreground borrowing, alternate writers, or request/worker priority handshakes.
"""
from contextlib import contextmanager, ExitStack, nullcontext
from yt_playlist.core import sqlite as sqlite3
import time

from .activity import check_cancellable_work
from yt_playlist.core.sqlite_lifecycle import begin_write, busy_timeout, reserve_joined_writer, set_busy_timeout


class _AdmissionBusy(Exception):
    pass


@contextmanager
def atomic_write(store, *, wait_seconds=1):
    """Reserve before reading mutable input; retry contention outside the lock.

    Repository commits defer to this unit. A caller's existing transaction keeps
    ownership through a savepoint. A caller already holding the connection lock cannot
    release that outer lock here, so contention is rejected immediately.
    """
    with _admitted(store, _atomic_unit, wait_seconds=wait_seconds):
        yield


@contextmanager
def _atomic_unit(conn):
    borrowed = conn.in_transaction
    with conn.atomic(join=True):
        # A joined deferred transaction also needs admission before its first
        # read of the mutable owner.
        if borrowed:
            reserve_joined_writer(conn)
        yield


@contextmanager
def reserved_write(store, *, timings=None, wait_seconds=1):
    """Own an idle connection for a publisher that explicitly commits/rolls back."""
    with ExitStack() as unit:
        with timings.measure('writer_admission') if timings else nullcontext():
            unit.enter_context(_admitted(store, _reserved_unit, wait_seconds=wait_seconds, timings=timings))
        yield


@contextmanager
def _reserved_unit(conn):
    if conn.in_transaction:
        raise RuntimeError('Cannot publish maintenance inside another transaction')
    try:
        begin_write(conn)
        yield
        if conn.in_transaction:
            conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


@contextmanager
def _admitted(store, enter, *, wait_seconds, timings=None):
    inherited_lock = store._lock.held_by_current_thread
    deadline = time.monotonic() + wait_seconds
    while True:
        check_cancellable_work()
        with timings.locked(store._lock) if timings else store._lock:
            conn = store.conn
            previous_timeout = busy_timeout(conn)
            set_busy_timeout(conn, 0)
            try:
                try:
                    with ExitStack() as unit:
                        try:
                            with timings.measure('reserve_writer') if timings else nullcontext():
                                unit.enter_context(enter(conn))
                        except sqlite3.OperationalError as error:
                            if getattr(error, 'sqlite_errorcode', 0) & 255 not in (
                                    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                                raise
                            raise _AdmissionBusy(error) from error
                        yield
                        return
                except _AdmissionBusy as blocked:
                    error = blocked.args[0]
            finally:
                set_busy_timeout(conn, previous_timeout)
        remaining = deadline - time.monotonic()
        if inherited_lock or remaining <= 0:
            raise error
        check_cancellable_work()
        time.sleep(min(.01, remaining))
