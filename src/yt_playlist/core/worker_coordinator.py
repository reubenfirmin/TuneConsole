"""One prioritized writer, independent background calculation and evidence readers.

Worker calculations run on a bounded executor with query-only connections.
They submit synchronous finalizers to the coordinator and may wait for those
results; the coordinator never waits for a calculation. Frontend writes take
priority over queued finalizers. Explicitly independent calculations may share
two bounded reader slots; evidence and explicit user calculations each retain
one independent reader slot. All local publications still use the sole writer.
"""
from concurrent.futures import Future, ThreadPoolExecutor
from collections import Counter
from contextvars import Context, ContextVar
from contextlib import ExitStack, contextmanager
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
INTERACTIVE = 2
BACKGROUND = 3
_CURRENT = ContextVar('tuneconsole_worker_coordinator', default=None)
_FINALIZER = ContextVar('tuneconsole_worker_finalizer', default=None)
_PRIORITY = ContextVar('tuneconsole_worker_priority', default=BACKGROUND)
_WORKERS = ContextVar('tuneconsole_worker_types', default=())
_SCHEDULED = ContextVar('tuneconsole_worker_scheduled', default=False)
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
    from yt_playlist.core.worker_phases import worker_phase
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
    workers: tuple = ()
    parallel: bool = False
    deadline: float | None = None
    cancellation: object = None
    current_work: object = None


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
        self._reading = Counter()
        self._running = set()
        self._worker_readers = Counter()
        self._worker_writers = set()
        self._stopping = False

    @property
    def stopping(self):
        return self._stopping

    @property
    def current(self):
        return _CURRENT.get() is self

    @property
    def scheduled(self):
        return self.current and _SCHEDULED.get()

    @property
    def writing(self):
        return self.current and threading.current_thread() is self._thread

    def start(self):
        with self._condition:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping = False
            # Two independent maintenance calculations, one evidence drain and
            # one explicit user calculation. A long sync or stream replacement
            # must not keep Start/Apply waiting for maintenance to finish.
            self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='worker-reader')
            self._thread = threading.Thread(target=self._run, name='worker-coordinator', daemon=True)
            self._thread.start()

    def submit(self, target, *, name='worker', priority=BACKGROUND, delay=0,
               key=None, interval=None, parallel=False):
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
                                     priority, next(self._order), interval, parallel=parallel)
            self.start()
            self._condition.notify_all()
            return future

    def cancel(self, key):
        with self._condition:
            if key in self._running:
                self._cancelled.add(key)
            turn = self._turns.pop(key, None)
            if turn is not None:
                turn.future.cancel()
            self._condition.notify_all()

    def call(self, target, *, name='command', priority=URGENT):
        if self.writing or self.current and priority != URGENT:
            return target()
        return self.submit(target, name=name, priority=priority).result()

    @contextmanager
    def worker(self, job):
        """Keep each worker type out of the reader and writer simultaneously."""
        job = str(getattr(job, 'value', job))
        workers = _WORKERS.get()
        if job in workers:
            yield
            return
        writing = self.writing
        with self._condition:
            if writing:
                # The sole writer must never wait for a reader that may need it.
                if self._worker_readers[job]:
                    raise RuntimeError(f'Worker {job} is still reading; schedule its calculation')
                self._worker_writers.add(job)
            else:
                self._condition.wait_for(lambda: job not in self._worker_writers)
                self._worker_readers[job] += 1
        token = _WORKERS.set((*workers, job))
        try:
            yield
        finally:
            _WORKERS.reset(token)
            with self._condition:
                if writing:
                    self._worker_writers.remove(job)
                else:
                    self._worker_readers[job] -= 1
                self._condition.notify_all()

    @contextmanager
    def _yield_workers(self):
        """A synchronous finalizer pauses every enclosing worker's reader."""
        workers = _WORKERS.get()
        with self._condition:
            self._worker_readers.subtract(workers)
            self._condition.notify_all()
        try:
            yield
        finally:
            with self._condition:
                self._condition.wait_for(lambda: not self._worker_writers.intersection(workers))
                self._worker_readers.update(workers)

    def _ready(self, key, turn):
        if key in self._running:
            return False
        if turn.publication:
            return not any(self._worker_readers[job] for job in turn.workers)
        # Ordinary maintenance remains serial. Stream work opts into one extra
        # calculation slot, so a held replacement cannot stop the active refill.
        limit = 2 if turn.priority == BACKGROUND and turn.parallel else 1
        return turn.priority == URGENT or self._reading[turn.priority] < limit

    def _take(self, *, urgent_only=False):
        now = self.clock()
        eligible = [(key, turn) for key, turn in self._turns.items()
                    if turn.due <= now and (not urgent_only or turn.priority == URGENT)
                    and self._ready(key, turn)]
        if not eligible:
            return None
        key, turn = min(eligible, key=lambda item: (item[1].priority, item[1].order))
        del self._turns[key]
        self._running.add(key)
        if turn.publication:
            self._worker_writers.update(turn.workers)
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
        require_compute_phase()
        from yt_playlist.core.db_context import active_request_read_in_transaction
        if self.writer is not None and active_request_read_in_transaction(self.writer):
            raise RuntimeError('Cannot hand off the writer inside a transaction')
        lock = getattr(self.writer, '_connection_lock', None)
        if lock is not None:
            if lock.held_by_current_thread:
                connection = getattr(self.writer, '_connection', None)
                if connection is not None and connection.in_transaction:
                    raise RuntimeError('Cannot hand off the writer inside a transaction')
                raise RuntimeError('Cannot hand off while holding the writer connection lock')
        elif self.writer is not None:
            connection = getattr(self.writer, '_connection', getattr(self.writer, 'conn', None))
            if connection is not None and connection.in_transaction:
                raise RuntimeError('Cannot hand off the writer inside a transaction')

    def dispatch_finalizer(self, target, *args, **kwargs):
        """Retain an admitted publication through shutdown without waiting for it."""
        if not self.current:
            raise RuntimeError('Only an admitted worker may dispatch output')
        require_unlocked()
        from yt_playlist.core.db_context import release_request_read
        from yt_playlist.core.work_budget import _CANCELLATION, _CURRENT_WORK, _CancellationState, _DEADLINE
        from yt_playlist.core.worker_phases import worker_publication
        deadline = _DEADLINE.get()
        prior_cancel = _CANCELLATION.get()
        cancellation = (_CancellationState(prior_cancel.should_stop, prior_cancel.stop_on_shutdown)
                        if prior_cancel is not None else None)
        current_work = _CURRENT_WORK.get()
        release_request_read()
        future = Future()
        publish = worker_publication(lambda: self.finalize(target, *args, **kwargs))
        with self._condition:
            self._turns[object()] = _Turn('worker finalize', publish, future,
                self.clock(), _PRIORITY.get(), next(self._order), publication=True,
                workers=_WORKERS.get(), deadline=deadline, cancellation=cancellation,
                current_work=current_work)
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
            from yt_playlist.core.worker_phases import waiting_for_publication
            with waiting_for_publication(), self._yield_workers():
                return self.dispatch_finalizer(target, *args, **kwargs).result()
        if _FINALIZER.get() is self:
            return _invoke_finalizer(target, *args, **kwargs)
        from yt_playlist.core.worker_phases import worker_phase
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
            # A frontend command already owns this writer. Its explicit atomic
            # unit keeps commit/rollback ownership across nested domain saves.
            # Background publications still require an idle writer on entry.
            joined = (_PRIORITY.get() == URGENT and getattr(connection, '_atomic_unit', False))
            if joined:
                with worker_phase('finalize'):
                    token = _FINALIZER.set(self)
                    try:
                        return _invoke_finalizer(target, *args, **kwargs)
                    finally:
                        _FINALIZER.reset(token)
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
                self._running.discard(key)
                if turn.publication:
                    self._worker_writers.difference_update(turn.workers)
                elif turn.priority != URGENT:
                    self._reading[turn.priority] -= 1
                self._condition.notify_all()
            return
        token = _CURRENT.set(self)
        priority_token = _PRIORITY.set(turn.priority)
        workers_token = _WORKERS.set(turn.workers)
        scheduled_token = _SCHEDULED.set(isinstance(key, str))
        budget_tokens = []
        if turn.publication and (turn.deadline is not None or turn.cancellation is not None
                                 or turn.current_work is not None):
            from yt_playlist.core.work_budget import _CANCELLATION, _CURRENT_WORK, _DEADLINE
            if turn.current_work is not None:
                budget_tokens.append((_CURRENT_WORK, _CURRENT_WORK.set(turn.current_work)))
            if turn.deadline is not None:
                budget_tokens.append((_DEADLINE, _DEADLINE.set(turn.deadline)))
            if turn.cancellation is not None:
                budget_tokens.append((_CANCELLATION, _CANCELLATION.set(turn.cancellation)))
        try:
            with ExitStack() as phase:
                if turn.priority != URGENT and not turn.publication and self.writer is not None:
                    from yt_playlist.core.db_context import RequestRead
                    from yt_playlist.core.read_role import background_reads
                    # Explicit user calculations use ordinary request reader
                    # capacity. Giving them a thread but charging the three
                    # background DB readers would recreate the same starvation.
                    if turn.priority != INTERACTIVE:
                        phase.enter_context(background_reads())
                    phase.enter_context(RequestRead(self.writer).entered())
                result = turn.target()
        except BaseException as exc:
            from yt_playlist.core.work_budget import WorkBudgetExceeded, WorkClosing
            if turn.priority != URGENT and not isinstance(exc, (WorkBudgetExceeded, WorkClosing)):
                logger.exception('Worker turn failed: %s', turn.name)
            turn.future.set_exception(exc)
            repeat = turn.interval
        else:
            turn.future.set_result(result)
            # A finalizer returns the calculation's scheduling decision to its
            # waiting reader. Replaying the publication itself would apply the
            # same result again while the reader starts its next calculation.
            repeat = result.after if isinstance(result, Again) and not turn.publication else turn.interval
        finally:
            for var, var_token in reversed(budget_tokens):
                var.reset(var_token)
            _SCHEDULED.reset(scheduled_token)
            _WORKERS.reset(workers_token)
            _PRIORITY.reset(priority_token)
            _CURRENT.reset(token)
        with self._condition:
            self._running.discard(key)
            cancelled = key in self._cancelled
            self._cancelled.discard(key)
            if turn.publication:
                self._worker_writers.difference_update(turn.workers)
            elif turn.priority != URGENT:
                self._reading[turn.priority] -= 1
            if repeat is not None:
                # A trigger during execution may already have queued the next
                # turn. Keep its earlier due time and its completion handle.
                if not self._stopping and key not in self._turns and not cancelled:
                    self._turns[key] = _Turn(turn.name, turn.target, Future(),
                        self.clock() + max(0, repeat), turn.priority, next(self._order), turn.interval,
                        parallel=turn.parallel)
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
                    if self._stopping and not any(self._reading.values()) and not self._turns:
                        self._executor.shutdown(wait=False)
                        return
                    due = min((turn.due for key, turn in self._turns.items()
                               if self._ready(key, turn)), default=None)
                    self._condition.wait(None if due is None else max(0, due - self.clock()))
                    continue
                _, turn = selected
                reading = turn.priority != URGENT and not turn.publication
                if reading:
                    self._reading[turn.priority] += 1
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
