"""A request borrows one independent, query-only reader of the application DB.

This includes repositories captured when controllers and template helpers were
constructed. Do not bypass request_view to acquire the writer for a read, copy
the database, or retry a rejected write on another connection. Submit mutations
through Activity; capture observations in the FAO journal. Query-only failures
identify callers that still need to fit that ownership contract.
"""
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
import threading

from yt_playlist.core.read_role import is_background_read
from yt_playlist.core.sqlite_lifecycle import enable_query_only


_REQUEST_READ = ContextVar('tuneconsole_request_reader', default=None)
_SQL_ONLY_READ = ContextVar('tuneconsole_sql_only_read', default=False)
_REQUEST_READ_SECONDS = 10


def request_view(source):
    scope = _REQUEST_READ.get()
    return scope.view() if scope is not None and scope.source is source else None


def release_request_read(*, failed=False):
    if (scope := _REQUEST_READ.get()) is not None:
        scope.release(failed=failed)


def has_active_request_read(source):
    scope = _REQUEST_READ.get()
    return scope is not None and scope.source is source and scope._view is not None


def active_request_read_in_transaction(source):
    scope = _REQUEST_READ.get()
    if scope is None or scope.source is not source:
        return False
    view = scope._view
    return view is not None and view._connection.in_transaction


def is_sql_only_read():
    return _SQL_ONLY_READ.get()


@contextmanager
def sql_only_request_read():
    """Open any lazy RequestRead in this block without file-retention leases.

    File collectors already own an exclusive collector lease on their domain
    root and only run SQL ownership checks. Releasing an outer RequestRead
    before entering the collector avoids self-starvation, and skipping
    _retained_readers() inside the collector avoids same-domain self-deadlock
    and cross-domain AB-BA deadlock.
    """
    release_request_read()
    token = _SQL_ONLY_READ.set(True)
    try:
        yield
    finally:
        release_request_read()
        _SQL_ONLY_READ.reset(token)


def read_in_isolated_view(source, fn, *args, **kwargs):
    """Run one synchronous read on its own query-only RequestRead.

    StreamingResponse generators execute concurrently with outer middleware's
    send_response(), which releases the enclosing HTTP RequestRead on every
    flushed frame. Giving each streamed read its own short-lived RequestRead
    prevents middleware flushes from closing active cursors mid-query while
    releasing the reader immediately once the read finishes.
    """
    with RequestRead(source).entered():
        return fn(*args, **kwargs)


@contextmanager
def _finalizer_writer():
    """Coordinator-only writer scope; never use this to repair a rejected SQL call."""
    release_request_read()
    token = _REQUEST_READ.set(None)
    try:
        yield
    finally:
        _REQUEST_READ.reset(token)


class RequestRead:
    def __init__(self, source):
        self.source = source
        self._resources = ExitStack()
        self._view = None
        self._lock = threading.RLock()

    def view(self):
        with self._lock:
            if self._view is None:
                # Reader construction and memory-fixture copying need the real
                # source handle, not the reader they are currently opening.
                from yt_playlist.core.work_budget import work_budget
                token = _REQUEST_READ.set(None)
                reader = None
                sql_only = _SQL_ONLY_READ.get()
                budget = nullcontext() if is_background_read() else work_budget(_REQUEST_READ_SECONDS)
                try:
                    with budget:
                        if not sql_only:
                            self._resources.enter_context(self.source._retained_readers())
                        if hasattr(self.source, '_admit_reader'):
                            self._resources.enter_context(self.source._admit_reader(track_context=False))
                        reader = self.source._acquire_reader(cached_statements=128)
                        if self.source._db_path is None:
                            with self.source._lock:
                                if self.source.conn.in_transaction:
                                    raise RuntimeError('Cannot copy uncommitted changes for analytics')
                                self.source._copy_memory_to(reader)
                            enable_query_only(reader.conn)
                    self._view = reader
                except BaseException:
                    if reader is not None:
                        self.source._release_reader(reader, failed=True)
                    self._resources.close()
                    raise
                finally:
                    _REQUEST_READ.reset(token)
            return self._view

    def release(self, *, failed=False):
        with self._lock:
            reader = self._view
            self._view = None
            try:
                if reader is not None:
                    self.source._release_reader(reader, failed=failed)
            finally:
                self._resources.close()

    @contextmanager
    def entered(self):
        token = _REQUEST_READ.set(self)
        failed = False
        try:
            yield self
        except BaseException:
            failed = True
            raise
        finally:
            self.release(failed=failed)
            _REQUEST_READ.reset(token)
