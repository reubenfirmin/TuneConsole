"""A request borrows one independent, query-only reader of the application DB.

This includes repositories captured when controllers and template helpers were
constructed. Do not bypass request_view to acquire the writer for a read, copy
the database, or retry a rejected write on another connection. Submit mutations
through Activity; capture observations in the FAO journal. Query-only failures
identify callers that still need to fit that ownership contract.
"""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import threading

from yt_playlist.repos.sqlite_lifecycle import enable_query_only


_REQUEST_READ = ContextVar('tuneconsole_request_reader', default=None)


def request_view(source):
    scope = _REQUEST_READ.get()
    return scope.view() if scope is not None and scope.source is source else None


def release_request_read():
    if (scope := _REQUEST_READ.get()) is not None:
        scope.release()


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
                token = _REQUEST_READ.set(None)
                reader = None
                try:
                    self._resources.enter_context(self.source._retained_readers())
                    reader = self.source._acquire_reader(cached_statements=128)
                    if self.source._db_path is None:
                        with self.source._lock:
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
