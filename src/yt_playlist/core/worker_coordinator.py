"""One prioritized writer, independent background calculation and evidence readers.

Worker calculations run on a bounded executor with query-only connections.
They submit synchronous finalizers to the coordinator and may wait for those
results; the coordinator never waits for a calculation. Frontend writes take
priority over queued finalizers. One calculation and one evidence drain may
run concurrently so a long calculation cannot delay foreground evidence.
"""
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import Context, ContextVar
from contextlib import ExitStack
from dataclasses import dataclass
from itertools import count
from functools import wraps
import inspect
import logging
import threading
import time

from yt_playlist.core.domain_lock import require_unlocked


URGENT = 0
EVIDENCE = 1
BACKGROUND = 2
_CURRENT = ContextVar('tuneconsole_worker_coordinator', default=None)
_FINALIZER = ContextVar('tuneconsole_worker_finalizer', default=None)
_PRIORITY = ContextVar('tuneconsole_worker_priority', default=BACKGROUND)
logger = logging.getLogger(__name__)


def checkpoint():
    """Let a domain operation hand off without constructing another runner.

    Standalone CLI operations simply carry on. Worker readers release their
    current read view here; frontend writes run independently of this boundary.
    """
    if (coordinator := _CURRENT.get()) is not None:
        coordinator.checkpoint()


def require_handoff_safe():
    """Reject a locked background network call before dispatching anything."""
    if (coordinator := _CURRENT.get()) is not None:
        coordinator.require_handoff_safe()


def finalize(target, *args, **kwargs):
    """Publish a bounded local result through the current coordinator's writer.

    Call this at the owning domain's explicit publication boundary, after
    acquisition and calculation. Never wrap an entire worker, retry a read-only
    error here, or perform provider work from the callback. Standalone commands
    retain their existing connection ownership; HTTP readers remain query-only.
    """
    coordinator = _CURRENT.get()
    if coordinator is not None:
        return coordinator.finalize(target, *args, **kwargs)
    from yt_playlist.controllers.worker_executions import worker_phase
    with worker_phase('finalize'):
        return _invoke_finalizer(target, *args, **kwargs)


def dispatch_finalizer(target, *args, **kwargs):
    """Queue completed local bookkeeping without waiting for the writer."""
    if (coordinator := _CURRENT.get()) is not None:
        return coordinator.dispatch_finalizer(target, *args, **kwargs)
    return finalize(target, *args, **kwargs)


def _invoke_finalizer(target, *args, **kwargs):
    result = target(*args, **kwargs)
    if inspect.isawaitable(result) or inspect.isgenerator(result) or inspect.isasyncgen(result):
        if inspect.iscoroutine(result) or inspect.isgenerator(result):
            result.close()
        raise TypeError('Worker finalize must be synchronous')
    return result


def finalizer(target):
    """Declare a domain's bounded local publication function explicitly.

    This is for prepared results, receipts and progress updates, never generic
    repository dispatch or an entire worker. Query-only errors must propagate;
    do not catch them and acquire the writer as a fallback.
    """
    @wraps(target)
    def publish(*args, **kwargs):
        return finalize(target, *args, **kwargs)
    return publish


def require_compute_phase():
    """Provider acquisition cannot run while a worker has the write capability."""
    if _FINALIZER.get() is not None:
        raise RuntimeError('Provider work is forbidden inside worker finalize')


def require_connection_role(connection):
    """Also guard raw connection/cursor references captured before a worker ran."""
    coordinator = _CURRENT.get()
    if (coordinator is not None and _PRIORITY.get() != URGENT
            and _FINALIZER.get() is not coordinator
            and connection is getattr(coordinator.writer, '_connection', None)):
        raise RuntimeError('Background SQL requires a reader; publish writes in finalize')


@dataclass(frozen=True)
class Again:
    """Return a turn to the scheduler without sleeping in the worker."""
    after: float


@dataclass
class _Turn:
    name: str
    target: object
    future: Future
    due: float
    priority: int
    order: int
    interval: float | None = None
    publication: bool = False


class WorkerCoordinator:
    def __init__(self, writer=None, *, clock=time.monotonic):
        self.writer = writer
        self.clock = clock
        self._condition = threading.Condition()
        self._turns = {}
        self._cancelled = set()
        self._order = count()
        self._thread = None
        self._executor = None
        self._reading = set()
        self._stopping = False

    @property
    def current(self):
        return _CURRENT.get() is self

    @property
    def writing(self):
        return self.current and threading.current_thread() is self._thread

    def start(self):
        with self._condition:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping = False
            self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='worker-reader')
            self._thread = threading.Thread(target=self._run, name='worker-coordinator', daemon=True)
            self._thread.start()

    def submit(self, target, *, name='worker', priority=BACKGROUND, delay=0,
               key=None, interval=None):
        """Coalesce named scheduled work; one-shot commands keep their own result."""
        with self._condition:
            if self._stopping:
                raise RuntimeError('Worker coordinator is closing')
            key = object() if key is None else key
            self._cancelled.discard(key)
            existing = self._turns.get(key)
            if existing is not None:
                existing.due = min(existing.due, self.clock() + delay)
                self._condition.notify_all()
                return existing.future
            future = Future()
            self._turns[key] = _Turn(name, target, future, self.clock() + delay,
                                     priority, next(self._order), interval)
            self.start()
            self._condition.notify_all()
            return future

    def cancel(self, key):
        with self._condition:
            self._cancelled.add(key)
            turn = self._turns.pop(key, None)
            if turn is not None:
                turn.future.cancel()
            self._condition.notify_all()

    def call(self, target, *, name='command', priority=URGENT):
        if self.writing or self.current and priority != URGENT:
            return target()
        return self.submit(target, name=name, priority=priority).result()

    def _take(self, *, urgent_only=False):
        now = self.clock()
        eligible = [(key, turn) for key, turn in self._turns.items()
                    if turn.due <= now and (not urgent_only or turn.priority == URGENT)
                    and (turn.publication or turn.priority == URGENT
                         or turn.priority not in self._reading)]
        if not eligible:
            return None
        key, turn = min(eligible, key=lambda item: (item[1].priority, item[1].order))
        del self._turns[key]
        return key, turn

    def checkpoint(self):
        """Refresh a calculation's reader at an unlocked domain boundary."""
        if not self.current or self.writing:
            require_compute_phase()
            return
        self.require_handoff_safe()
        from yt_playlist.core.db_context import release_request_read
        release_request_read()

    def require_handoff_safe(self):
        if not self.current or self.writing:
            return
        require_unlocked()
        if self.writer is not None and self.writer.conn.in_transaction:
            raise RuntimeError('Cannot hand off the writer inside a transaction')
        require_compute_phase()
        lock = getattr(self.writer, '_connection_lock', None)
        if lock is not None and lock.held_by_current_thread:
            raise RuntimeError('Cannot hand off while holding the writer connection lock')

    def dispatch_finalizer(self, target, *args, **kwargs):
        """Retain an admitted publication through shutdown without waiting for it."""
        if not self.current:
            raise RuntimeError('Only an admitted worker may dispatch output')
        require_unlocked()
        from yt_playlist.core.db_context import release_request_read
        from yt_playlist.controllers.worker_executions import worker_publication
        release_request_read()
        future = Future()
        publish = worker_publication(lambda: self.finalize(target, *args, **kwargs))
        with self._condition:
            self._turns[object()] = _Turn('worker finalize', publish, future,
                self.clock(), _PRIORITY.get(), next(self._order), publication=True)
            self._condition.notify_all()
        return future

    def finalize(self, target, *args, **kwargs):
        """Grant the sole writer only for a synchronous local publication.

        Repository calls inside the callback share this writer. Nested local
        publishers may join the scope; they cannot hand off or call providers.
        The next calculation gets a fresh committed reader. An unfinished write
        is rolled back here, never left for another command to accidentally commit.
        """
        if not self.current:
            raise RuntimeError('Only an admitted worker may finalize output')
        if not self.writing:
            from yt_playlist.controllers.worker_executions import waiting_for_publication
            with waiting_for_publication():
                return self.dispatch_finalizer(target, *args, **kwargs).result()
        if _FINALIZER.get() is self:
            return _invoke_finalizer(target, *args, **kwargs)
        from yt_playlist.controllers.worker_executions import worker_phase
        if self.writer is None:
            with worker_phase('finalize'):
                token = _FINALIZER.set(self)
                try:
                    return _invoke_finalizer(target, *args, **kwargs)
                finally:
                    _FINALIZER.reset(token)
        from yt_playlist.core.db_context import _finalizer_writer
        with _finalizer_writer(), self.writer._connection_lock:
            connection = self.writer._connection
            if connection.in_transaction:
                raise RuntimeError('Worker finalize requires an idle writer')
            with worker_phase('finalize'):
                token = _FINALIZER.set(self)
                try:
                    result = _invoke_finalizer(target, *args, **kwargs)
                    if connection.in_transaction:
                        raise RuntimeError('Worker finalize left an unfinished transaction')
                    return result
                finally:
                    try:
                        if connection.in_transaction:
                            connection.rollback()
                    finally:
                        _FINALIZER.reset(token)

    def _execute(self, key, turn):
        Context().run(self._execute_turn, key, turn)

    def _execute_turn(self, key, turn):
        if not turn.future.set_running_or_notify_cancel():
            with self._condition:
                if turn.priority != URGENT and not turn.publication:
                    self._reading.discard(turn.priority)
                self._condition.notify_all()
            return
        token = _CURRENT.set(self)
        priority_token = _PRIORITY.set(turn.priority)
        try:
            with ExitStack() as phase:
                if turn.priority != URGENT and not turn.publication and self.writer is not None:
                    from yt_playlist.core.db_context import RequestRead
                    from yt_playlist.core.read_role import background_reads
                    phase.enter_context(background_reads())
                    phase.enter_context(RequestRead(self.writer).entered())
                result = turn.target()
        except BaseException as exc:
            if turn.priority != URGENT:
                logger.exception('Worker turn failed: %s', turn.name)
            turn.future.set_exception(exc)
            repeat = turn.interval
        else:
            turn.future.set_result(result)
            repeat = result.after if isinstance(result, Again) else turn.interval
        finally:
            _PRIORITY.reset(priority_token)
            _CURRENT.reset(token)
        with self._condition:
            if turn.priority != URGENT and not turn.publication:
                self._reading.discard(turn.priority)
            if repeat is not None:
                # A trigger during execution may already have queued the next
                # turn. Keep its earlier due time and its completion handle.
                if not self._stopping and key not in self._turns and key not in self._cancelled:
                    self._turns[key] = _Turn(turn.name, turn.target, Future(),
                        self.clock() + max(0, repeat), turn.priority, next(self._order), turn.interval)
            self._condition.notify_all()

    def _run(self):
        # Start with an empty context: requests must never lend their reader,
        # cancellation scope or transaction context to the writer thread.
        Context().run(self._serve)

    def _serve(self):
        while True:
            with self._condition:
                selected = self._take()
                if selected is None:
                    if self._stopping and not self._reading:
                        self._executor.shutdown(wait=False)
                        return
                    due = min((turn.due for turn in self._turns.values()
                               if turn.publication or turn.priority == URGENT
                               or turn.priority not in self._reading), default=None)
                    self._condition.wait(None if due is None else max(0, due - self.clock()))
                    continue
                _, turn = selected
                reading = turn.priority != URGENT and not turn.publication
                if reading:
                    self._reading.add(turn.priority)
                    self._executor.submit(self._execute, *selected)
            if not reading:
                self._execute(*selected)

    def shutdown(self):
        """Discard disposable scheduled work; drain admitted user commands."""
        with self._condition:
            self._stopping = True
            for key, turn in list(self._turns.items()):
                if turn.priority != URGENT and not turn.publication:
                    del self._turns[key]
                    turn.future.cancel()
                else:
                    turn.due = self.clock()
            self._condition.notify_all()

    def join(self, timeout=None):
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            return not thread.is_alive()
        return True
