"""Connection-lock serialization decorator shared by SQLiteDatabase and repositories."""
from functools import wraps

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.db_diagnostics import database_operation


def synchronized(method):
    """Serialize a DAO method on the shared connection's re-entrant lock.

    The lock releases between calls, so long network-bound work in callers never blocks the DB.
    A failed call that entered on an idle connection must settle its own pending
    writes before releasing the lock. Enclosing transactions keep their owner.
    """
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with database_operation(method.__qualname__), self._lock:
            conn = self.conn
            borrowed = conn.in_transaction
            try:
                check_cancellable_work()
                return method(self, *args, **kwargs)
            except BaseException:
                # A bare execute or commit can fail with its transaction still
                # open. Never let a later repository call commit that action.
                # Startup/replacement may already have retired this handle.
                if (not borrowed and self.conn is conn
                        and not getattr(conn, '_handle_closed', False) and conn.in_transaction):
                    conn.rollback()
                raise
    return wrapper
