"""The coordinator's wall clock and context-local worker attribution."""
import threading
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import chain

_RUNNING = ContextVar('worker_execution', default=())


class WorkerClock:
    """Close one wall-clock interval whenever a worker enters or leaves a grant."""

    def __init__(self, monotonic):
        self.monotonic = monotonic
        self.lock = threading.RLock()
        self.observed = self._since = monotonic()
        self._active = {}
        self._closed = deque()

    def _interval(self, end):
        grants = tuple(self._active.values())
        state = 'idle'
        if grants:
            state = 'finalize' if any(phase == 'finalize' for _, _, phase, _ in grants) else 'read'
        return self._since, end, state, grants

    def transition(self, execution, job, phase):
        with self.lock:
            previous = self._active.get(id(execution))
            old = previous[2] if previous else None
            if phase == old:
                return old
            tick = self.monotonic()
            if tick > self._since:
                self._closed.append(self._interval(tick))
                while self._closed and self._closed[0][1] <= tick - 3600:
                    self._closed.popleft()
            self._since = tick
            if phase:
                self._active[id(execution)] = (execution, job, phase, tick)
            else:
                self._active.pop(id(execution), None)
            return old

    def snapshot(self, tick):
        """Include the open interval without splitting it on every audit request.

        Keep the grants until provisional polls resolve. An empty poll can drop
        out without losing any other reader or writer active at that instant.
        Durations are deltas between monotonic timestamps in nanoseconds.
        """
        start = max(self.observed, tick - 3600)
        jobs, timeline = {}, []
        for begin, end, state, grants in chain(self._closed, (self._interval(tick),)):
            begin = max(begin, start)
            duration = round((end - start) * 1e9) - round((begin - start) * 1e9)
            if duration <= 0:
                continue
            readers, writers = [], []
            for execution, job, phase, entered in grants:
                if not execution.record:
                    continue
                index = jobs.setdefault(job, len(jobs))
                if phase == 'finalize':
                    writers.append([index, round((end - entered) * 1e9)])
                else:
                    readers.append(index)
            if len(readers) + len(writers) != len(grants):
                # An empty poll withdrew its grant after this interval closed.
                state = 'finalize' if writers else 'read' if readers else 'idle'
            if state == 'idle' and timeline and timeline[-1][1] == 'idle':
                timeline[-1][0] += duration
            else:
                timeline.append([duration, state, readers, writers])
        return start, list(jobs), timeline

    def coalesce_idle(self):
        """Keep a single open idle interval without writing empty polls."""
        if not self._active:
            self._closed.clear()
            self._since = self.observed

    def flushed(self, tick):
        self.observed = self._since = tick
        self._closed.clear()


@contextmanager
def worker_phase(phase):
    """Attribute only the innermost job; nested publishers share their grant."""
    running = _RUNNING.get()
    if not running:
        yield
        return
    controller, job, execution = running[-1]
    previous = controller.phase_clock.transition(execution, job, phase)
    try:
        yield
    finally:
        controller.phase_clock.transition(execution, job, previous)


@contextmanager
def waiting_for_publication():
    """Neither queue waiting nor diagnostic file I/O holds a worker phase."""
    with worker_phase(None):
        running = _RUNNING.get()
        if running and not running[-1][2].provisional:
            running[-1][0].observe()
        try:
            yield
        finally:
            if running and not running[-1][2].provisional:
                running[-1][0].observe()


def worker_publication(target):
    """Carry job attribution to the writer without copying reader capabilities."""
    running = _RUNNING.get()
    if running:
        controller, job, _ = running[-1]
        # A dispatched publication may outlive its calculation.
        running = ((controller, job, Execution()),)

    def publish():
        token = _RUNNING.set(running)
        try:
            return target()
        finally:
            _RUNNING.reset(token)

    return publish


def skip_current_record():
    """Mark the innermost active worker execution so no ledger row is persisted."""
    stack = _RUNNING.get()
    if stack:
        stack[-1][2].record = False


def set_current_status(status):
    """Update the innermost active worker execution status."""
    stack = _RUNNING.get()
    if stack:
        stack[-1][2].status = status


@dataclass
class Execution:
    status: str = 'completed'
    result: str = ''
    record: bool = True
    provisional: bool = False

    def completed(self, value):
        """Retain a small outcome, never the worker's song/model payload."""
        if isinstance(value, int) and not isinstance(value, bool):
            self.result = f'{value:,} processed'
        elif isinstance(value, dict):
            self.status = value.get('outcome', value.get('status', self.status))
            if value.get('deferred'):
                self.status = 'deferred'
            if isinstance(value.get('count'), int):
                self.result = f"{value['count']:,} processed"
            if value.get('error') or value.get('exit_code') not in (None, 0):
                self.status = 'failed'
            if value.get('exit_code') is not None:
                self.result = f"Exit code {value['exit_code']}"
        elif getattr(value, 'error', None):
            self.status = 'failed'
        elif getattr(value, 'outcome', None):
            self.status = value.outcome
        elif getattr(value, 'status', None) in {'failed', 'deferred', 'cancelled'}:
            self.status = value.status
