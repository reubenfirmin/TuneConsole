"""Admit work to the prioritized writer and bounded independent reader executor.

Use start_worker/schedule for background calculations and submit/command/to_thread
for foreground mutations. HTTP reads remain independent. Observations append to
the FAO journal and its evidence reader queues short writer finalizers.
"""
import asyncio
import threading
import time
from contextlib import contextmanager, nullcontext

from yt_playlist.core.work_budget import (
    WorkClosing, _CANCELLATION, _CURRENT_WORK, _CancellationState, _DEADLINE,
    cancellable_work, check_cancellable_work, check_stopping, interrupt_query, work_budget,
)
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.core.work_errors import WorkBudgetExceeded
from yt_playlist.core.worker_coordinator import Again, WorkerCoordinator, BACKGROUND, URGENT
from yt_playlist.core.db_context import release_request_read


class Activity:
    def command(self, target, *args, **kwargs):
        """Run a short mutation on the frontend work queue (the coordinator's writer)."""
        if self.coordinator.writing:
            return target(*args, **kwargs)
        return self.submit(target, *args, **kwargs).result()

    def __init__(self):
        self._condition = threading.Condition()
        self._accepting = True
        self.closing_reason = None
        self._active = {}
        self.coordinator = WorkerCoordinator()
        self.executions = None

    def run_worker(self, job, target, *args, outcome=None, skip_empty=False, **kwargs):
        def execute():
            with self.coordinator.worker(job):
                if self.executions is None:
                    return target(*args, **kwargs)
                return self.executions.run(job, target, *args, outcome=outcome, skip_empty=skip_empty, **kwargs)
        return self.coordinator.call(execute, name=str(getattr(job, 'value', job)), priority=BACKGROUND)

    @contextmanager
    def worker_run(self, job):
        with self.coordinator.worker(job):
            with self.executions.track(job) if self.executions is not None else nullcontext() as execution:
                yield execution

    def worker(self, job, target, *args, outcome=None, skip_empty=False, **kwargs):
        """Admit a worker run; accounting happens when execution actually begins."""
        return self.wrap(str(getattr(job, 'value', job)), self.run_worker, job, target,
                         *args, outcome=outcome, skip_empty=skip_empty, **kwargs)

    @property
    def accepting(self):
        with self._condition:
            return self._accepting

    @property
    def active(self):
        with self._condition:
            return tuple(self._active.values())

    def open(self):
        with self._condition:
            if not self._accepting and self._active:
                raise RuntimeError("Cannot restart while application work is still draining")
            self._accepting = True
            self.closing_reason = None

    def close_admission(self, reason="shutdown"):
        with self._condition:
            if reason == "shutdown" or self._accepting or self.closing_reason == "idle":
                self.closing_reason = reason
            self._accepting = False

    def resume_idle(self):
        with self._condition:
            if self.closing_reason == "idle":
                self._accepting = True
                self.closing_reason = None

    def resume_restart(self):
        # Abandoning a pending restart must allow new work even while previously
        # admitted mutations finish. A real shutdown always takes precedence.
        with self._condition:
            if self.closing_reason == "restart":
                self._accepting = True
                self.closing_reason = None

    def admit(self, name):
        with self._condition:
            parent = _CURRENT_WORK.get()
            if not self._accepting and not (parent and parent[0] is self and parent[1] in self._active):
                raise WorkClosing("TuneConsole is closing. Please wait.")
            token = object()
            self._active[token] = name

        def release():
            with self._condition:
                self._active.pop(token, None)
                self._condition.notify_all()

        release.token = token
        return release

    @contextmanager
    def entered(self, release):
        context = _CURRENT_WORK.set((self, release.token))
        try:
            yield
        finally:
            _CURRENT_WORK.reset(context)

    def wrap(self, name, target, *args, **kwargs):
        # Reserve before scheduling, so shutdown cannot pass between submission and execution.
        release = self.admit(name)

        def run():
            try:
                with self.entered(release), work_span(name):
                    return target(*args, **kwargs)
            finally:
                release()

        run.release = release
        return run

    def start_worker(self, target, *, args=(), kwargs=None, name=None, worker=None, outcome=None,
                     priority=BACKGROUND, parallel=False):
        release = getattr(target, 'release', None)
        token = getattr(release, 'token', None) if release is not None else None
        admitted_name = None
        if worker is None and token is not None and not args and not kwargs:
            with self._condition:
                admitted_name = self._active.get(token)
        if worker is not None:
            run = self.worker(worker, target, *args, outcome=outcome, **(kwargs or {}))
        elif admitted_name is not None:
            run = target
        else:
            run = self.wrap(name or target.__name__, target, *args, **(kwargs or {}))
        try:
            future = self.coordinator.submit(
                run, name=name or worker or admitted_name or target.__name__,
                priority=priority, parallel=parallel,
            )
        except BaseException:
            run.release()
            raise
        future.add_done_callback(lambda f: run.release() if f.cancelled() else None)
        return future

    def schedule(self, name, target, *, delay=0, interval=None, priority=BACKGROUND, parallel=False):
        """Schedule a bounded turn. Waiting for its due time is not active work."""
        def turn():
            try:
                run = self.wrap(name, target)
            except WorkClosing:
                # A scheduled turn is disposable until admitted. Closing may
                # race with dequeue; keep interval=None loops alive across
                # recoverable restart/idle pauses, and stop on shutdown.
                if self.closing_reason in ('restart', 'idle'):
                    return Again(1.0)
                return
            return run()

        return self.coordinator.submit(turn, name=name,
            key=name, delay=delay, interval=interval, priority=priority, parallel=parallel)

    def checkpoint(self):
        self.coordinator.checkpoint()

    async def to_thread(self, target, *args, **kwargs):
        # Cancellation of an awaiting request must not hide a still-running remote mutation.
        return await asyncio.shield(asyncio.wrap_future(self.submit(target, *args, **kwargs)))

    def submit(self, target, *args, **kwargs):
        release_request_read()
        run = self.wrap(getattr(target, '__name__', 'user command'), target, *args, **kwargs)
        try:
            future = self.coordinator.submit_mutation(run, name=getattr(target, '__name__', 'user command'))
        except BaseException:
            run.release()
            raise
        future.add_done_callback(lambda f: run.release() if f.cancelled() else None)
        return future

    def wait(self, timeout):
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._active:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)
        return True


def step_turn(steps, *, default_delay=0):
    """Advance a coordinator generator step cleanly, returning `(more, value)`."""
    try:
        delay = next(steps)
    except StopIteration as finished:
        return False, finished.value
    return True, Again(default_delay if delay is None else delay)


def activity_for(ctx):
    """Also supports small explicitly assembled application contexts."""
    if not hasattr(ctx, "work"):
        ctx.work = Activity()
    # Small assembled contexts use the same contract as Ctx, including contexts
    # which provided Activity before attaching their Store.
    store = getattr(ctx, 'store', None)
    if ctx.work.coordinator.writer is None and store is not None and hasattr(type(store), 'conn'):
        ctx.work.coordinator.writer = store
    return ctx.work
