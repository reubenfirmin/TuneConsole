"""Pinned SQLite runtime binding for TuneConsole.

All application SQLite access routes through this module so local dev, CI,
container, Flatpak, and macOS builds execute the exact same SQLite release.
"""
import sqlean as _sqlean

PINNED_SQLITE_VERSION = '3.55.0'


def verify_sqlite_version() -> str:
    actual = _sqlean.sqlite_version
    if actual != PINNED_SQLITE_VERSION:
        raise RuntimeError(
            f'Expected pinned SQLite {PINNED_SQLITE_VERSION}, got {actual}'
        )
    return actual


verify_sqlite_version()

from sqlite3.dump import _iterdump as _stdlib_iterdump

for _name in dir(_sqlean):
    if not _name.startswith('__') and _name != 'extensions':
        globals()[_name] = getattr(_sqlean, _name)


class Cursor(_sqlean.Cursor):
    def _refresh_authorizer(self):
        conn = self.connection
        if getattr(conn, '_uncached', False) and getattr(conn, '_authorizer', None) is not None:
            _sqlean.Connection.set_authorizer(conn, conn._authorizer)

    def execute(self, sql, parameters=()):
        self._refresh_authorizer()
        return super().execute(sql, parameters)

    def executemany(self, sql, parameters):
        self._refresh_authorizer()
        return super().executemany(sql, parameters)


class Connection(_sqlean.Connection):
    def __init__(self, *args, **kwargs):
        cached = kwargs['cached_statements'] if 'cached_statements' in kwargs else (
            args[6] if len(args) > 6 else 128
        )
        self._uncached = cached <= 0
        self._authorizer = None
        super().__init__(*args, **kwargs)

    def cursor(self, factory=Cursor):
        return super().cursor(factory)

    def set_authorizer(self, callback):
        self._authorizer = callback
        return super().set_authorizer(callback)

    def iterdump(self, *, filter=None):
        return _stdlib_iterdump(self, filter=filter)

    def __exit__(self, exc_type, exc_val, exc_tb):
        # Match CPython stdlib sqlite3.Connection.__exit__ instead of sqlean's
        # self.commit()/rollback() dispatch so subclass hooks run once per exit.
        if exc_type is None and exc_val is None and exc_tb is None:
            _sqlean.Connection.commit(self)
        else:
            _sqlean.Connection.rollback(self)
        return False


def connect(database, *args, **kwargs):
    kwargs.setdefault('factory', Connection)
    return _sqlean.connect(database, *args, **kwargs)
