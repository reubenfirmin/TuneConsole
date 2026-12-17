"""One prioritized writer, independent background calculation and evidence readers.

Worker calculations run on a bounded executor with query-only connections.
They submit synchronous finalizers to the coordinator and may wait for those
results; the coordinator never waits for a calculation. Frontend writes take
priority over queued finalizers. Explicitly independent calculations may share
two bounded reader slots. Evidence, interactive calculations and custom commands
each retain one slot. All local publications still use the sole writer.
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
from typing import Protocol

from yt_playlist.core.domain_lock import require_unlocked
from yt_playlist.core.worker_phases import WorkerClock


URGENT = 0
EVIDENCE = 1
INTERACTIVE = 2
BACKGROUND = 3
CUSTOM_COMMAND = 4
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


class CoordinatorWork(Protocol):
    """Scheduling unit admitted to the coordinator: UI mutation, worker turn, or worker publication."""

    name: str
    target: object
    future: Future
    due: float
    priority: int
    order: int
    workers: tuple
    is_reader_work: bool
    discard_on_shutdown: bool
    log_failures: bool

    def ready(self, coordinator) -> bool: ...
    def on_take(self, coordinator) -> None: ...
    def on_release(self, coordinator) -> None: ...
    def enter_execution(self, coordinator, phase: ExitStack) -> None: ...
    def next_delay(self, result) -> float | None: ...
    def error_delay(self) -> float | None: ...
    def reschedule(self, due: float, order: int) -> 'CoordinatorWork | None': ...


@dataclass
class UIDrivenMutation:
    """Foreground UI-driven mutation executed on the sole writer; never auto-repeats as a worker."""

    name: str
    target: object
    future: Future
    due: float
    order: int
    priority: int = URGENT
    workers: tuple = ()
    is_reader_work: bool = False
    discard_on_shutdown: bool = False
    log_failures: bool = False

    def ready(self, coordinator) -> bool:
        return True

    def on_take(self, coordinator) -> None:
        pass

    def on_release(self, coordinator) -> None:
        pass

    def enter_execution(self, coordinator, phase: ExitStack) -> None:
        pass

    def next_delay(self, result) -> float | None:
        return None

    def error_delay(self) -> float | None:
        return None

    def reschedule(self, due: float, order: int) -> None:
        return None


@dataclass
class WorkerPublication:
    """One-shot worker finalizer queued by a reader turn onto the sole writer."""

    name: str
    target: object
    future: Future
    due: float
    priority: int
    order: int
    workers: tuple = ()
    deadline: float | None = None
    cancellation: object = None
    current_work: object = None
    is_reader_work: bool = False
    discard_on_shutdown: bool = False

    @property
    def log_failures(self) -> bool:
        return self.priority != URGENT

    def ready(self, coordinator) -> bool:
        return not any(coordinator._worker_readers[job] for job in self.workers)

    def on_take(self, coordinator) -> None:
        coordinator._worker_writers.update(self.workers)

    def on_release(self, coordinator) -> None:
        coordinator._worker_writers.difference_update(self.workers)

    def enter_execution(self, coordinator, phase: ExitStack) -> None:
        if self.deadline is not None or self.cancellation is not None or self.current_work is not None:
            from yt_playlist.core.work_budget import _CANCELLATION, _CURRENT_WORK, _DEADLINE
            for var, value in ((_CURRENT_WORK, self.current_work),
                               (_DEADLINE, self.deadline),
                               (_CANCELLATION, self.cancellation)):
                if value is not None:
                    phase.callback(var.reset, var.set(value))

    def next_delay(self, result) -> float | None:
        # Finalizers deliver the worker's scheduling result to its waiting reader
        # without re-running the publication itself.
        return None

    def error_delay(self) -> float | None:
        return None

    def reschedule(self, due: float, order: int) -> None:
        return None


@dataclass
class WorkerTurn:
    """Scheduled or reactive background worker calculation executing on the reader pool."""

    name: str
    target: object
    future: Future
    due: float
    order: int
    priority: int = BACKGROUND
    interval: float | None = None
    parallel: bool = False
    workers: tuple = ()
    is_reader_work: bool = True
    discard_on_shutdown: bool = True
    log_failures: bool = True

    def ready(self, coordinator) -> bool:
        # Ordinary maintenance remains serial. Stream work opts into one extra
        # calculation slot, so a held replacement cannot stop the active refill.
        limit = 2 if self.priority == BACKGROUND and self.parallel else 1
        return coordinator._reading[self.priority] < limit

    def on_take(self, coordinator) -> None:
        pass

    def on_release(self, coordinator) -> None:
        coordinator._reading[self.priority] -= 1

    def enter_execution(self, coordinator, phase: ExitStack) -> None:
        if coordinator.writer is not None:
            from yt_playlist.core.db_context import RequestRead
            from yt_playlist.core.read_role import background_reads
            # User actions use ordinary request reader capacity.
            if self.priority not in (INTERACTIVE, CUSTOM_COMMAND):
                phase.enter_context(background_reads())
            phase.enter_context(RequestRead(coordinator.writer).entered())

    def next_delay(self, result) -> float | None:
        return result.after if isinstance(result, Again) else self.interval

    def error_delay(self) -> float | None:
        return self.interval

    def reschedule(self, due: float, order: int) -> 'WorkerTurn':
        return WorkerTurn(
            self.name, self.target, Future(), due, order,
            priority=self.priority, interval=self.interval, parallel=self.parallel, workers=self.workers,
        )


class WorkerCoordinator:
    def __init__(self, writer=None, *, clock=time.monotonic):
        self.writer = writer
        self.clock = clock
        self.phase_clock = WorkerClock(clock)
        self._condition = threading.Condition()
        self._turns = {}
        self._cancelled = set()
        self._order = count()
        self._thread = None
        self._executor = None
        self._reading = Counter()
        self._running = set()
        self._woken = set()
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
            # A script can run for minutes. Keep its serial queue independent
            # of both maintenance readers, evidence and interactive work.
            self._executor = ThreadPoolExecutor(max_workers=5, thread_name_prefix='worker-reader')
            self._thread = threading.Thread(target=self._run, name='worker-coordinator', daemon=True)
            self._thread.start()

    def submit_mutation(self, target, *, name='user command'):
        """Queue a single foreground UI-driven mutation on the sole writer thread."""
        with self._condition:
            if self._stopping:
                raise RuntimeError('Worker coordinator is closing')
            future = Future()
            self._turns[object()] = UIDrivenMutation(name, target, future, self.clock(), next(self._order))
            self.start()
            self._condition.notify_all()
            return future

    def submit(self, target, *, name='worker', priority=BACKGROUND, delay=0,
               key=None, interval=None, parallel=False):
        """Coalesce named scheduled worker turns; URGENT priority submits a UI mutation."""
        if priority == URGENT:
            if interval is not None or parallel:
                raise ValueError('UI mutations cannot configure worker intervals or parallel reader slots')
            return self.submit_mutation(target, name=name)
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
            self._turns[key] = WorkerTurn(
                name, target, future, self.clock() + delay, next(self._order),
                priority=priority, interval=interval, parallel=parallel,
            )
            self.start()
            self._condition.notify_all()
            return future

    def wake(self, key):
        """Bring a scheduled repeating turn forward immediately, or record a rerun if running."""
        with self._condition:
            if key in self._cancelled:
                return False
            turn = self._turns.get(key)
            if turn is not None:
                turn.due = min(turn.due, self.clock())
                self._condition.notify_all()
                return True
            if key in self._running:
                self._woken.add(key)
                return True
            return False

    def cancel(self, key):
        with self._condition:
            if key in self._running:
                self._cancelled.add(key)
            self._woken.discard(key)
            turn = self._turns.pop(key, None)
            if turn is not None:
                turn.future.cancel()
            self._condition.notify_all()

    def call(self, target, *, name='command', priority=URGENT):
        if priority == URGENT:
            if self.writing:
                return target()
            return self.submit_mutation(target, name=name).result()
        if self.current:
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
        return turn.ready(self)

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
        turn.on_take(self)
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
            self._turns[object()] = WorkerPublication(
                'worker finalize', publish, future, self.clock(), _PRIORITY.get(), next(self._order),
                workers=_WORKERS.get(), deadline=deadline, cancellation=cancellation,
                current_work=current_work,
            )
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
                turn.on_release(self)
                self._condition.notify_all()
            return
        token = _CURRENT.set(self)
        priority_token = _PRIORITY.set(turn.priority)
        workers_token = _WORKERS.set(turn.workers)
        scheduled_token = _SCHEDULED.set(isinstance(key, str))
        try:
            with ExitStack() as phase:
                turn.enter_execution(self, phase)
                result = turn.target()
        except BaseException as exc:
            from yt_playlist.core.work_budget import WorkBudgetExceeded, WorkClosing
            if turn.log_failures and not isinstance(exc, (WorkBudgetExceeded, WorkClosing)):
                logger.exception('Worker turn failed: %s', turn.name)
            turn.future.set_exception(exc)
            repeat = turn.error_delay()
        else:
            turn.future.set_result(result)
            repeat = turn.next_delay(result)
        finally:
            _SCHEDULED.reset(scheduled_token)
            _WORKERS.reset(workers_token)
            _PRIORITY.reset(priority_token)
            _CURRENT.reset(token)
        with self._condition:
            self._running.discard(key)
            cancelled = key in self._cancelled
            self._cancelled.discard(key)
            woken = key in self._woken
            self._woken.discard(key)
            turn.on_release(self)
            if repeat is not None and not self._stopping and key not in self._turns and not cancelled:
                delay = 0 if woken else max(0, repeat)
                next_turn = turn.reschedule(self.clock() + delay, next(self._order))
                if next_turn is not None:
                    self._turns[key] = next_turn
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
                reading = turn.is_reader_work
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
                if turn.discard_on_shutdown:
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
