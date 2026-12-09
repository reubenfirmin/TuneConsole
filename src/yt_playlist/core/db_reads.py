"""Short-lived committed-data reads without publication revision tracking."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from collections import OrderedDict
from copy import deepcopy
from yt_playlist.core.activity import check_cancellable_work, work_budget
from yt_playlist.core.read_role import is_background_read
from yt_playlist.core.sqlite_lifecycle import enable_query_only, establish_committed_view

MAX_BACKGROUND_READERS = 3
READ_SECONDS = 10
_ADMITTED_GATES = ContextVar('tuneconsole_admitted_reader_gates', default=frozenset())


def is_gate_admitted(source):
    return not is_background_read() or source._background_readers in _ADMITTED_GATES.get()


@contextmanager
def _admission(source, *, track_context=True):
    """Limit concurrent background readers; foreground reads are never queued."""
    if not is_background_read():
        yield
        return
    gate = source._background_readers
    held = _ADMITTED_GATES.get()
    if gate in held:
        yield
        return
    token = None
    while not gate.acquire(timeout=.025):
        check_cancellable_work()
    try:
        check_cancellable_work()
        if track_context:
            token = _ADMITTED_GATES.set(held | {gate})
        yield
    finally:
        if token is not None:
            _ADMITTED_GATES.reset(token)
        gate.release()


@contextmanager
def read_sql_snapshot(source):
    """Pin committed SQL for a mechanical read that needs no application repositories.

    Publication still rechecks its lease inside every writer transaction. These
    inspections do not publish by a revision guard, so constructing every domain
    controller and its temporary projections for each read serves no purpose.
    Memory stores use a private SQLite copy.
    """
    if source._db_path is None:
        with source.read_snapshot() as snapshot:
            yield snapshot.store.conn
        return
    # A SQL-only inspection does not read retained artifacts. Its connection
    # owns the database handle lease; callers that read files own those domain
    # fences explicitly, rather than fencing every artifact domain here.
    from yt_playlist.core.db_context import has_active_request_read
    gate = nullcontext() if has_active_request_read(source) else _admission(source)
    with gate:
        acquire = getattr(source, '_acquire_reader', None)
        if acquire is not None:
            reader = acquire(bind_repositories=False, cached_statements=128)
        else:
            reader = source._make_reader(bind_repositories=False)
        failed = False
        try:
            check_cancellable_work()
            establish_committed_view(reader.conn, pinned=True)
            yield reader.conn
        except BaseException:
            failed = True
            raise
        finally:
            if acquire is not None:
                source._release_reader(reader, failed=failed)
            else:
                reader.conn.close()


def make_pinned_memo():
    """Return a bounded per-response memoizer for pinned read views."""
    memo = OrderedDict()

    def calculate(name, prepare, _owner=None):
        if name in memo:
            memo.move_to_end(name)
            return deepcopy(memo[name])
        value = prepare()
        memo[name] = deepcopy(value)
        if len(memo) > 32:
            memo.popitem(last=False)
        return value

    return calculate


@contextmanager
def read_view(source, make_reader, *, retain_files, pinned=False,
              preparation=False, seconds=...):
    """Bound admission and query time; never retain a snapshot or transaction after the call."""
    # Explicit worker computations may retain a snapshot while doing substantial
    # CPU work. Their cancellation owner, rather than an HTTP read deadline,
    # governs that lifetime. Ordinary request readers retain the default bound.
    if seconds is ...:
        seconds = None if is_background_read() else READ_SECONDS
    with (work_budget(seconds) if seconds is not None else nullcontext()), retain_files(), _admission(source):
        reader = None
        failed = False
        try:
            check_cancellable_work()
            if preparation and getattr(source, '_snapshot_revisions', None) is not None:
                from yt_playlist.core.db_snapshot import read_snapshot
                with read_snapshot(source, make_reader, read_transaction=pinned) as snapshot:
                    yield snapshot.store
                    return
            # Ordinary reads need no SQL authorizer dependency tracking, so
            # SQLite can reuse pooled connections and compiled statements.
            if source._db_path is not None:
                reader = source._acquire_reader(cached_statements=128)
            else:
                reader = make_reader(cached_statements=128)
                # In-memory fixtures have no shared database file. Production
                # file readers use ordinary committed reads without copying pages.
                with source._lock:
                    if source.conn.in_transaction:
                        raise RuntimeError('Cannot copy uncommitted changes for analytics')
                    source._copy_memory_to(reader)
                enable_query_only(reader.conn)
            if pinned:
                pin = getattr(source, '_pin_reader', None)
                if pin is not None:
                    pin(reader.conn)
                else:
                    establish_committed_view(reader.conn, pinned=True)
                # Repeated work within this response sees the same SQL snapshot.
                # Drop these values with the connection; no invalidation needed.
                reader._memoized_read = make_pinned_memo()
            yield reader
        except BaseException:
            failed = True
            raise
        finally:
            if reader is not None:
                source._release_reader(reader, failed=failed)
