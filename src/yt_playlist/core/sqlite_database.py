"""SQLite connections, schema transitions and bounded read connections.

Application construction and retained files are supplied by a lifecycle collaborator.
"""
from yt_playlist.core import sqlite as sqlite3
import threading
from contextlib import contextmanager, nullcontext
from pathlib import Path

from yt_playlist.core.activity import check_cancellable_work, interrupt_query, work_budget
from yt_playlist.core.db_reads import (
    MAX_BACKGROUND_READERS, READ_SECONDS, _admission, is_gate_admitted, make_pinned_memo, read_view,
)
from yt_playlist.core.db_context import is_sql_only_read, request_view
from yt_playlist.core.db_snapshot import read_snapshot
from yt_playlist.core.db_revisions import Revisions
from yt_playlist.core.db_diagnostics import DiagnosticConnection
from yt_playlist.core.connection_lock import ConnectionLock
from yt_playlist.core.work_diagnostics import MaintenanceDiagnostics
from yt_playlist.core.db_locks import synchronized
from yt_playlist.core.read_role import is_background_read
from yt_playlist.core.sqlite_lifecycle import (
    configure_connection_pragmas, enable_query_only, enable_wal,
    ensure_incremental_auto_vacuum, establish_committed_view,
)

MAX_POOLED_READERS = 8


class SQLiteDatabase:
    @property
    def _read_only(self):
        return self.__dict__.get('_query_only', False) or request_view(self) is not None

    @property
    def _is_private_reader(self):
        return bool(self.__dict__.get('_query_only', False))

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
        self._reader_pool = []
        self._reader_pool_lock = threading.Lock()
        self._reader_pool_closed = False
        self.conn = sqlite3.connect(str(db_path), uri=True, check_same_thread=False,
                                    factory=DiagnosticConnection)
        try:
            application.attach(self)
            self._configure_connection()
            self._lock = ConnectionLock()
            self.conn._repository_lock = self._lock
            self._connection._before_close_callbacks.append(self._close_reader_pool)
            self._evidence_state_lock = threading.Lock()
            self._background_readers = threading.BoundedSemaphore(MAX_BACKGROUND_READERS)
            self.maintenance_diagnostics = MaintenanceDiagnostics()
        except BaseException:
            self.conn.close()
            raise

    def _configure_connection(self):
        self.conn.row_factory = sqlite3.Row
        read_only = getattr(self.conn, '_is_reader', False)
        configure_connection_pragmas(self.conn, file_backed=self._db_path is not None,
                                     read_only=read_only)
        if read_only and self._db_path is not None:
            enable_query_only(self.conn)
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
        from yt_playlist.util.matching import candidate_name
        self.conn.create_function('groom_artist_name', 1, candidate_name, deterministic=True)

    def _close_reader_pool(self, *, permanent=True):
        with self._reader_pool_lock:
            if permanent:
                self._reader_pool_closed = True
            pooled = list(self._reader_pool)
            self._reader_pool.clear()
        for reader in pooled:
            try:
                reader.conn.close()
            except sqlite3.Error:
                pass

    def _admit_reader(self, *, track_context=True):
        if is_gate_admitted(self):
            return nullcontext()
        return _admission(self, track_context=track_context)

    def _acquire_reader(self, *, bind_repositories=True, cached_statements=128):
        if self._db_path is not None and cached_statements > 0:
            with self._reader_pool_lock:
                if not self._reader_pool_closed and self._reader_pool:
                    return self._reader_pool.pop()
        return self._make_reader(bind_repositories=bind_repositories,
                                 cached_statements=cached_statements)

    def _release_reader(self, reader, *, failed=False):
        lock = getattr(reader, '_connection_lock', None)
        held = lock is not None and lock.held_by_current_thread
        if held and not failed:
            raise RuntimeError('Cannot release a pooled reader while holding its connection lock')
        reader._memoized_read = None
        conn = reader.conn
        conn._pinned_epoch = None
        if not getattr(conn, '_handle_closed', False):
            for cursor in tuple(conn._handle_cursors):
                try:
                    cursor.close()
                except sqlite3.Error:
                    pass
            if conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    failed = True
        if (not failed and not held and self._db_path is not None and getattr(reader, '_poolable', False)
                and not getattr(conn, '_handle_closed', False)):
            with self._reader_pool_lock:
                if not self._reader_pool_closed and len(self._reader_pool) < MAX_POOLED_READERS:
                    self._reader_pool.append(reader)
                    return
        conn.close()

    def _file_signature(self):
        parts = []
        for suffix in ('', '-wal'):
            target = Path(str(self._db_path) + suffix)
            try:
                st = target.stat()
                parts.append((st.st_mtime_ns, st.st_size))
            except OSError:
                parts.append(None)
        return tuple(parts)

    def _sync_data_version(self, active):
        source = getattr(self, '_evidence_source', self)
        writer = source._connection
        lock = getattr(writer, '_epoch_lock', nullcontext())
        if source._db_path is not None:
            dv = active.execute('PRAGMA data_version').fetchone()[0]
            with lock:
                previous = getattr(active, '_last_data_version', None)
                if dv != previous:
                    if previous is not None and writer._write_epoch == getattr(active, '_seen_write_epoch', -1):
                        writer._write_epoch += 1
                    active._last_data_version = dv
                    active._seen_write_epoch = writer._write_epoch
                return writer._write_epoch, getattr(source, '_database_generation', 0)
        with lock:
            current = (writer._write_epoch, getattr(source, '_database_generation', 0))
        if getattr(active, '_is_reader', False):
            captured = getattr(active, '_memory_epoch', None)
            if captured is None or captured != current:
                return None
        return current

    def _current_epoch(self):
        source = getattr(self, '_evidence_source', self)
        writer = source._connection
        with getattr(writer, '_epoch_lock', nullcontext()):
            return writer._write_epoch, getattr(source, '_database_generation', 0)

    def _pin_reader(self, conn):
        """Establish a committed read snapshot and stamp its epoch only when uncontended.

        A concurrent write committing while ``establish_committed_view`` runs
        makes it ambiguous whether ``conn`` pinned the pre-commit or post-commit
        WAL snapshot. Treat that racing read as uncacheable (``_pinned_epoch = None``)
        rather than risking stamping stale rows under the newer live epoch.
        """
        before = self._current_epoch()
        establish_committed_view(conn, pinned=True)
        after = self._sync_data_version(conn)
        conn._pinned_epoch = after if after == before else None
        return conn._pinned_epoch

    def db_epoch(self, conn=None):
        """Return a committed-state cache key without touching the writer handle from readers."""
        source = getattr(self, '_evidence_source', self)
        active = conn if conn is not None else self.conn
        writer = source._connection
        if active.in_transaction:
            pinned = getattr(active, '_pinned_epoch', None) if getattr(active, '_is_reader', False) else None
            lock = getattr(writer, '_epoch_lock', nullcontext())
            with lock:
                current = (writer._write_epoch, getattr(source, '_database_generation', 0))
            if pinned is not None and current == pinned:
                return pinned
            return None
        return self._sync_data_version(active)

    def _bind_repositories(self):
        # SQL repositories and the connection share the same serving lock.
        self.conn._repository_lock = self._lock
        self._application.bind(self)

    def _retained_readers(self):
        return self._application.readers(self)

    def _copy_memory_to(self, reader):
        """Copy the database and its connection-local state under the source lock."""
        self.conn.backup(reader.conn, pages=128, progress=lambda *_: check_cancellable_work())
        with getattr(self._connection, '_epoch_lock', nullcontext()):
            reader.conn._memory_epoch = (self._connection._write_epoch, getattr(self, '_database_generation', 0))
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
            effective_seconds = (None if is_background_read() else READ_SECONDS) if seconds is ... else seconds
            budget = work_budget(effective_seconds) if effective_seconds is not None else nullcontext()
            with budget:
                check_cancellable_work()
                if preparation and getattr(self, '_snapshot_revisions', None) is not None:
                    with read_snapshot(self, self._make_reader, read_transaction=pinned) as snapshot:
                        yield snapshot.store
                        return
                started = pinned and not current.conn.in_transaction
                previous_memo = getattr(current, '_memoized_read', None) if started else None
                try:
                    if started:
                        self._pin_reader(current.conn)
                        current._memoized_read = make_pinned_memo()
                    yield current
                finally:
                    if started:
                        current._memoized_read = previous_memo
                        current.conn._pinned_epoch = None
                        if current.conn.in_transaction:
                            current.conn.rollback()
            return
        if getattr(self, '_read_only', False):
            yield self
            return
        retain = nullcontext if is_sql_only_read() else self._retained_readers
        with read_view(self, self._make_reader, retain_files=retain,
                       pinned=pinned, preparation=preparation, seconds=seconds) as reader:
            yield reader

    def _make_reader(self, *, bind_repositories=True, cached_statements=0):
        reader = type(self).__new__(type(self))
        reader._db_path = self._db_path
        reader._application = self._application
        reader._evidence_source = getattr(self, '_evidence_source', self)
        reader._background_readers = self._background_readers
        path = self._db_path.as_uri() + '?mode=ro' if self._db_path else ':memory:'
        reader.conn = sqlite3.connect(path, uri=self._db_path is not None,
                                      check_same_thread=False, cached_statements=cached_statements,
                                      factory=DiagnosticConnection)
        try:
            reader.conn._is_reader = True
            self._application.attach_reader(self, reader)
            reader._configure_connection()
            reader._lock = ConnectionLock()
            reader.conn._repository_lock = reader._lock
            reader._read_only = True
            reader._poolable = bool(self._db_path is not None and bind_repositories and cached_statements > 0)
            reader.maintenance_diagnostics = self.maintenance_diagnostics
            if self._db_path is not None:
                # A freshly opened connection starts at data_version=1. Only bump
                # the source epoch when the on-disk database/WAL changed without an
                # intervening local write, so growing the reader pool never causes
                # spurious cache invalidations.
                sig = self._file_signature()
                dv = reader.conn.execute('PRAGMA data_version').fetchone()[0]
                with getattr(self._connection, '_epoch_lock', nullcontext()):
                    previous_sig = getattr(self, '_last_file_sig', None)
                    if (previous_sig is not None and sig != previous_sig
                            and self._connection._write_epoch == getattr(self, '_last_file_sig_epoch', -1)):
                        self._connection._write_epoch += 1
                    self._last_file_sig = sig
                    self._last_file_sig_epoch = self._connection._write_epoch
                    reader.conn._last_data_version = dv
                    reader.conn._seen_write_epoch = self._connection._write_epoch
            if self._db_path is not None and bind_repositories:
                reader._bind_repositories()
            return reader
        except BaseException:
            reader.conn.close()
            raise

    def memoized_read(self, name, prepare, *, owner=None):
        calculate = getattr(self, '_memoized_read', None)
        return calculate(name, prepare, owner) if calculate is not None else prepare()

    def capture_revisions(self, dependencies, *, blocking=True):
        """Capture snapshot revisions and external data_version under the writer lock."""
        source = getattr(self, '_evidence_source', self)
        revisions = getattr(source, '_snapshot_revisions', None)
        if revisions is None:
            return None
        writer_lock = getattr(source, '_connection_lock', source._lock)
        writer_conn = getattr(source, '_connection', source.conn)
        if not writer_lock.acquire(blocking=blocking):
            return None
        try:
            captured = revisions.capture(dependencies)
            external = writer_conn.execute('PRAGMA data_version').fetchone()[0]
            generation = getattr(source, '_database_generation', 0)
        finally:
            writer_lock.release()
        return id(revisions), generation, captured, external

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
        self._close_reader_pool(permanent=False)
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
