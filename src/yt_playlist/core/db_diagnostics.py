"""Time SQLite work separately from connection locks, without logging SQL or values."""
from collections import deque
from contextlib import contextmanager
import hashlib
from itertools import islice
import json
import logging
import os
from pathlib import Path
from yt_playlist.core import sqlite as sqlite3
import stat
import sys
import tempfile
import threading
from time import monotonic, thread_time

from yt_playlist.core.work_diagnostics import current_phase
from yt_playlist.core.worker_coordinator import require_connection_role
from yt_playlist.core.db_handles import Connection as HandleConnection, Cursor as HandleCursor
from yt_playlist.core.sqlite_lifecycle import begin_atomic_savepoint, begin_write, record_storage_details, release_atomic_savepoint, rollback_atomic_savepoint
from yt_playlist.core.lock_diagnostics import (
    LockWaitDiagnostics, SLOW_LOCK_SECONDS, _operation, _outcome,
    database_lock_wait, database_operation,
)

logger = logging.getLogger("yt_playlist.database")
SLOW_SQL_SECONDS = .25


def _site():
    frame = sys._getframe(1)
    try:
        wrappers = {__name__, HandleConnection.__module__, begin_write.__module__}
        while frame and frame.f_globals.get('__name__') in wrappers:
            frame = frame.f_back
        return f"{Path(frame.f_code.co_filename).name}:{frame.f_lineno}" if frame else "unknown"
    finally:
        del frame


def _warn_sql(sql, elapsed, stage, error):
    verb = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
    if verb not in {"SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP",
                    "PRAGMA", "COMMIT", "ROLLBACK", "BEGIN", "SAVEPOINT", "RELEASE", "VACUUM",
                    "REINDEX", "ANALYZE"}:
        verb = "statement"
    logger.warning("Slow SQL: operation=%s phase=%s elapsed=%.3fs stage=%s outcome=%s "
                   "statement=%s sql_id=%s site=%s", _operation.get(), current_phase(), elapsed,
                   stage, _outcome(error), verb, hashlib.sha256(sql.encode()).hexdigest()[:12], _site())


def _warn_storage(conn, error, stage):
    code = getattr(error, 'sqlite_errorcode', 0)
    if code & 255 not in (sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR):
        return
    try:
        detail = _storage_detail(conn, error, stage)
    except Exception as diagnostic_error:
        # Diagnostics must preserve the original storage error even when
        # resolving a temporary directory or inspecting capacity also fails.
        detail = dict(pid=os.getpid(), code=code, stage=stage,
                      diagnostic_error=type(diagnostic_error).__name__)
    logger.warning('SQLite storage failure: %s', json.dumps(detail, sort_keys=True))


def _storage_detail(conn, error, stage):
    code = error.sqlite_errorcode
    detail = dict(pid=os.getpid(), code=code, name=getattr(error, 'sqlite_errorname', ''),
                  stage=stage, operation=_operation.get(), phase=current_phase(), site=_site())
    paths = {'system_temp': '/tmp', 'cwd': os.getcwd(), 'python_temp': tempfile.gettempdir()}
    paths.update({key: os.environ[key] for key in ('TMPDIR', 'SQLITE_TMPDIR') if key in os.environ})
    try:
        record_storage_details(conn, detail)
        for _, schema, path in detail['databases']:
            if path:
                paths['database_' + schema] = str(Path(path).parent)
    except Exception as diagnostic_error:
        detail['sqlite_probe_error'] = type(diagnostic_error).__name__
    detail['filesystems'] = {}
    for name, path in paths.items():
        try:
            usage = os.statvfs(path)
            detail['filesystems'][name] = dict(path=path, device=os.stat(path).st_dev,
                available_bytes=usage.f_bavail * usage.f_frsize, available_inodes=usage.f_favail)
        except (OSError, AttributeError) as diagnostic_error:
            detail['filesystems'][name] = dict(path=path, error=type(diagnostic_error).__name__)
    # SQLite immediately unlinks its temporary files (or opens unnamed O_TMPFILE
    # descriptors on SQLite 3.54+ / Linux). A directory-size scan misses them;
    # inspect a bounded number of this process's own descriptors.
    detail['sqlite_temporary_files'] = []
    temp_roots = tuple(Path(path) for name, path in paths.items()
                       if name in ('system_temp', 'python_temp', 'TMPDIR', 'SQLITE_TMPDIR'))
    try:
        for descriptor in islice(Path('/proc/self/fd').iterdir(), 256):
            try:
                target = str(descriptor.readlink())
                is_etilqs = 'etilqs_' in target
                is_tmpfile = False
                if not is_etilqs and target.endswith(' (deleted)'):
                    clean = Path(target.removesuffix(' (deleted)'))
                    is_tmpfile = (clean.name.startswith('#') and clean.name[1:].isdigit()
                                  and any(clean.is_relative_to(root) for root in temp_roots))
                if is_etilqs or is_tmpfile:
                    info = descriptor.stat()
                    if stat.S_ISREG(info.st_mode):
                        detail['sqlite_temporary_files'].append(dict(
                            path=target, bytes=info.st_size, allocated_bytes=info.st_blocks * 512))
            except OSError:
                continue
    except OSError:
        pass
    return detail


class PublicationTimings:
    """Separate maintenance lock ownership, writes and durability work without logging data."""

    def __init__(self):
        self.stages = {}

    @contextmanager
    def measure(self, name):
        started = monotonic(), thread_time()
        try:
            yield
        finally:
            self._record(name, started)

    def _record(self, name, started):
        self.stages[name] = {'wall_s': monotonic() - started[0],
                             'cpu_s': thread_time() - started[1]}

    @contextmanager
    def locked(self, lock):
        started = monotonic(), thread_time()
        with lock:
            self._record('lock_wait', started)
            with self.measure('lock'):
                yield

    def report(self, outcome):
        held = self.stages.get('lock', {}).get('wall_s', 0)
        logger.log(logging.INFO if held >= SLOW_LOCK_SECONDS else logging.DEBUG,
                   'Maintenance publication: phase=%s outcome=%s stages=%s', current_phase(),
                   outcome, {name: {key: round(value, 6) for key, value in times.items()}
                             for name, times in self.stages.items()})


class DiagnosticCursor(HandleCursor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._start("")

    def _start(self, sql):
        self._sql, self._elapsed, self._reported = sql, 0., False
        self._buffer = deque()
        self._batch_size = 2
        self._exhausted = False

    def close(self):
        self._buffer.clear()
        return super().close()

    def _call(self, stage, target, *args):
        conn = self.connection
        require_connection_role(conn)
        started = monotonic()
        error = None
        try:
            return target(*args)
        except StopIteration:
            raise
        except BaseException as exc:
            error = exc
            _warn_storage(conn, exc, stage)
            raise
        finally:
            if (error is None and stage in ("execute", "executemany", "executescript")
                    and not getattr(conn, '_is_reader', False)):
                changes = conn.total_changes
                if (changes != getattr(conn, '_last_total_changes', 0)
                        or stage == "executescript"
                        or self._sql.lstrip().upper().startswith(
                            ('CREATE ', 'DROP ', 'ALTER ', 'ATTACH ', 'DETACH ', 'VACUUM'))):
                    conn._last_total_changes = changes
                    if hasattr(conn, 'bump_write_epoch'):
                        conn.bump_write_epoch()
                    else:
                        conn._write_epoch = getattr(conn, '_write_epoch', 0) + 1
            # Sum only time inside SQLite, excluding Python work between fetches.
            try:
                self._elapsed += monotonic() - started
                if self._elapsed >= SLOW_SQL_SECONDS and (not self._reported or error is not None):
                    self._reported = True
                    _warn_sql(self._sql, self._elapsed, stage, error)
            finally:
                # Do not create an exception/frame/cursor cycle of our own.
                error = None

    def execute(self, sql, parameters=()):
        self._start(sql)
        return self._call("execute", super().execute, sql, parameters)

    def executemany(self, sql, parameters):
        self._start(sql)
        return self._call("executemany", super().executemany, sql, parameters)

    def executescript(self, sql):
        self._start(sql)
        return self._call("executescript", super().executescript, sql)

    def fetchone(self):
        if self._buffer:
            return self._buffer.popleft()
        if self._exhausted:
            return None
        return self._call("fetchone", super().fetchone)

    def fetchmany(self, size=None):
        want = self.arraysize if size is None else size
        if not self._buffer:
            if self._exhausted:
                return []
            args = () if size is None else (size,)
            return self._call("fetchmany", super().fetchmany, *args)
        rows = []
        while self._buffer and len(rows) < want:
            rows.append(self._buffer.popleft())
        remaining = want - len(rows)
        if remaining > 0 and not self._exhausted:
            more = self._call("fetchmany", super().fetchmany, remaining)
            if len(more) < remaining:
                self._exhausted = True
            rows.extend(more)
        return rows

    def fetchall(self):
        if not self._buffer:
            if self._exhausted:
                return []
            return self._call("fetchall", super().fetchall)
        rows = list(self._buffer)
        self._buffer.clear()
        if not self._exhausted:
            rows.extend(self._call("fetchall", super().fetchall))
            self._exhausted = True
        return rows

    def __iter__(self):
        return self

    def __next__(self):
        if self._buffer:
            return self._buffer.popleft()
        if self._exhausted:
            raise StopIteration
        # Ramp batch size (2 -> 16 -> 64) so short/1-row loops avoid over-fetching
        # while multi-row scans amortize role checks, locks and monotonic() 64x.
        batch_size = self._batch_size
        rows = self._call("iterate", super().fetchmany, batch_size)
        if not rows:
            self._exhausted = True
            raise StopIteration
        if len(rows) < batch_size:
            self._exhausted = True
        elif batch_size < 64:
            self._batch_size = 16 if batch_size == 2 else 64
        self._buffer.extend(rows)
        return self._buffer.popleft()


class DiagnosticConnection(HandleConnection):
    def __init__(self, database, *args, **kwargs):
        self._epoch_lock = threading.Lock()
        self._write_epoch = 0
        self._last_total_changes = 0
        self._is_reader = False
        super().__init__(database, *args, **kwargs)

    def bump_write_epoch(self):
        with self._epoch_lock:
            self._write_epoch += 1
            return self._write_epoch
    @contextmanager
    def atomic(self, *, join=False):
        """Commit an admitted unit and its receipt together across repository calls.

        Repository helpers normally finish their own writes. During this explicit
        outer unit, their commits defer to its owner; any rollback aborts the unit.
        The caller must hold its connection lock throughout.

        With join=True an existing caller transaction retains commit/rollback
        ownership. A savepoint rolls back only this unit if it fails.
        """
        if getattr(self, '_atomic_unit', False):
            if not join:
                raise RuntimeError('An atomic unit requires an idle connection')
            try:
                yield
            except BaseException:
                self._atomic_failed = True
                raise
            return
        borrowed = self.in_transaction
        if borrowed and not join:
            raise RuntimeError('An atomic unit requires an idle connection')
        if borrowed:
            begin_atomic_savepoint(self)
        else:
            begin_write(self)
        self._atomic_unit = True
        self._atomic_joined = borrowed
        self._atomic_failed = False
        try:
            yield
            if self._atomic_failed:
                raise RuntimeError('A repository rolled back the atomic unit')
            if borrowed:
                release_atomic_savepoint(self)
            else:
                self._finish('COMMIT', super().commit)
        except BaseException:
            if borrowed:
                # SQLite can abort the whole transaction on an interrupted
                # write, removing its savepoints along with the pending rows.
                if self.in_transaction:
                    rollback_atomic_savepoint(self)
            else:
                self._finish('ROLLBACK', super().rollback)
            raise
        finally:
            self._atomic_unit = False
            self._atomic_joined = False

    def cursor(self, factory=DiagnosticCursor):
        return super().cursor(factory)

    def execute(self, sql, parameters=()):
        return super().execute(sql, parameters)

    def executemany(self, sql, parameters):
        return super().executemany(sql, parameters)

    def executescript(self, sql):
        if getattr(self, '_atomic_unit', False):
            raise RuntimeError('Scripts cannot implicitly commit an atomic unit')
        return super().executescript(sql)

    def _finish(self, sql, target, *args):
        require_connection_role(self)
        started = monotonic()
        error = None
        try:
            if sql == "COMMIT":
                # Bracket SQLite's COMMIT with epoch bumps (seqlock style) so a
                # reader pinning a WAL snapshot mid-commit cannot stamp stale
                # rows under the post-commit live epoch.
                self.bump_write_epoch()
            result = target(*args)
            if sql == "COMMIT":
                self.bump_write_epoch()
                self._last_total_changes = self.total_changes
            return result
        except BaseException as exc:
            error = exc
            _warn_storage(self, exc, 'transaction')
            raise
        finally:
            elapsed = monotonic() - started
            if elapsed >= SLOW_SQL_SECONDS:
                _warn_sql(sql, elapsed, "transaction", error)

    def commit(self):
        if getattr(self, '_atomic_unit', False):
            return
        return self._finish("COMMIT", super().commit)

    def rollback(self):
        if getattr(self, '_atomic_unit', False):
            self._atomic_failed = True
            if self._atomic_joined:
                return
        return self._finish("ROLLBACK", super().rollback)

    def __exit__(self, *args):
        if getattr(self, '_atomic_unit', False):
            self._atomic_failed |= args[0] is not None
            return False
        return self._finish("COMMIT" if args[0] is None else "ROLLBACK", super().__exit__, *args)
