"""SQLite connections, schema transitions and bounded read connections.

Application construction and retained files are supplied by a lifecycle collaborator.
"""
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from yt_playlist.core.activity import check_cancellable_work, interrupt_query
from yt_playlist.core.db_reads import MAX_READERS, ReaderDiagnostics, read_view
from yt_playlist.core.db_context import request_view
from yt_playlist.core.db_snapshot import read_snapshot
from yt_playlist.core.db_revisions import Revisions
from yt_playlist.core.db_diagnostics import DiagnosticConnection
from yt_playlist.core.connection_lock import ConnectionLock
from yt_playlist.core.work_diagnostics import MaintenanceDiagnostics
from yt_playlist.repos.base import synchronized
from yt_playlist.repos.sqlite_lifecycle import (
    enable_foreign_keys, enable_wal, ensure_incremental_auto_vacuum,
)


class SQLiteDatabase:
    @property
    def _read_only(self):
        return self.__dict__.get('_query_only', False) or request_view(self) is not None

    @_read_only.setter
    def _read_only(self, value):
        self._query_only = value

    @property
    def conn(self):
        reader = request_view(self)
        return reader._connection if reader is not None else self._connection

    @conn.setter
    def conn(self, value):
        self._connection = value

    @property
    def _lock(self):
        reader = request_view(self)
        return reader._connection_lock if reader is not None else self._connection_lock

    @_lock.setter
    def _lock(self, value):
        self._connection_lock = value

    def __init__(self, db_path, application):
        self._db_path = None if str(db_path) == ':memory:' else Path(db_path).resolve()
        self._application = application
        self.conn = sqlite3.connect(str(db_path), uri=True, check_same_thread=False,
                                    factory=DiagnosticConnection)
        try:
            application.attach(self)
            self._configure_connection()
            self._lock = ConnectionLock()
            self.conn._repository_lock = self._lock
            self._evidence_state_lock = threading.Lock()
            self._analytics_readers = threading.BoundedSemaphore(MAX_READERS)
            self._background_readers = threading.BoundedSemaphore(MAX_READERS - 1)
            self._reader_diagnostics = ReaderDiagnostics()
            self.maintenance_diagnostics = MaintenanceDiagnostics()
        except BaseException:
            self.conn.close()
            raise

    def _configure_connection(self):
        self.conn.row_factory = sqlite3.Row
        enable_foreign_keys(self.conn)
        self.conn.set_progress_handler(interrupt_query, 1000)
        from yt_playlist.util.matching import search_squash
        self.conn.create_function('searchnorm', 1, search_squash, deterministic=True)
        from yt_playlist.util.genre_catalog import normalize
        self.conn.create_function('tastenorm', 1, normalize, deterministic=True)
        # Install matchers before queries can retain active statements. SQLite
        # cannot replace a function while another cursor is still reading.
        from yt_playlist.util.song_versions import song_family
        self.conn.create_function('groom_song_family', 1,
                                  lambda value: song_family(value or ''), deterministic=True)
        from yt_playlist.repos.catalog_artist_evidence import candidate_name
        self.conn.create_function('groom_artist_name', 1, candidate_name, deterministic=True)

    def _bind_repositories(self):
        # SQL repositories and the connection share the same serving lock.
        self.conn._repository_lock = self._lock
        self._application.bind(self)

    def _retained_readers(self):
        return self._application.readers(self)

    def _copy_memory_to(self, reader):
        """Copy the database and its connection-local state under the source lock."""
        self.conn.backup(reader.conn, pages=128, progress=lambda *_: check_cancellable_work())
        self._application.copy_memory_state(self, reader)
        reader._bind_repositories()

    @contextmanager
    def read_snapshot(self, *, dependencies=None, memo=None, allow_stale_keys=frozenset()):
        with self._retained_readers():
            with read_snapshot(self, self._make_reader, dependencies=dependencies, memo=memo,
                               allow_stale_keys=allow_stale_keys) as snapshot:
                yield snapshot

    @contextmanager
    def read_view(self, *, pinned=False, preparation=False, seconds=...):
        current = request_view(self)
        if current is not None:
            if pinned and not current.conn.in_transaction:
                current.conn.execute('BEGIN')
            yield current
            return
        if getattr(self, '_read_only', False):
            yield self
            return
        with read_view(self, self._make_reader, retain_files=self._retained_readers,
                       pinned=pinned, preparation=preparation, seconds=seconds) as reader:
            yield reader

    def _make_reader(self, *, bind_repositories=True, cached_statements=0):
        reader = type(self).__new__(type(self))
        reader._db_path = self._db_path
        reader._application = self._application
        reader._evidence_source = getattr(self, '_evidence_source', self)
        reader._analytics_readers = self._analytics_readers
        path = self._db_path.as_uri() + '?mode=ro' if self._db_path else ':memory:'
        reader.conn = sqlite3.connect(path, uri=self._db_path is not None,
                                      check_same_thread=False, cached_statements=cached_statements,
                                      factory=DiagnosticConnection)
        try:
            self._application.attach_reader(self, reader)
            reader._configure_connection()
            reader._lock = ConnectionLock()
            reader.conn._repository_lock = reader._lock
            reader._read_only = True
            reader.maintenance_diagnostics = self.maintenance_diagnostics
            if self._db_path is not None and bind_repositories:
                reader._bind_repositories()
            return reader
        except BaseException:
            reader.conn.close()
            raise

    def memoized_read(self, name, prepare, *, owner=None):
        calculate = getattr(self, '_memoized_read', None)
        return calculate(name, prepare, owner) if calculate is not None else prepare()

    @classmethod
    def open_current(cls, db_path):
        """Open a validated preparation database without migrations or startup repair."""
        from yt_playlist.core.migrations import current, regular
        store = cls(db_path)
        try:
            current.validate(store.conn)
            if regular.validate(store.conn) != len(regular.CHANGES):
                from yt_playlist.core.schema_contract import MigrationError
                raise MigrationError('Domain preparation requires all regular schema changes')
            store._bind_repositories()
            if not enable_wal(store.conn):
                raise RuntimeError('Domain preparation requires WAL readers')
            store._snapshot_revisions = Revisions(store.conn)
            return store
        except BaseException:
            store.conn.close()
            raise

    @synchronized
    def init_schema(self):
        from yt_playlist.core.migrations import migrate
        try:
            if getattr(self, '_snapshot_revisions', None) is not None:
                Revisions.unbind(self.conn)
            # Complete bounded schema changes before any application owner binds.
            migrate(self.conn, prepare_change=lambda name, now: self._application.prepare_migration(self, name, now))
            if 'settings' not in self.__dict__:
                self._bind_repositories()
            self._application.repair(self)
            if self._db_path is not None:
                ensure_incremental_auto_vacuum(self.conn)
            if self._db_path is not None and not enable_wal(self.conn):
                raise RuntimeError('Database requires WAL for nonblocking background readers')
            self._snapshot_revisions = Revisions(self.conn)
        except BaseException:
            self.conn.close()
            raise
