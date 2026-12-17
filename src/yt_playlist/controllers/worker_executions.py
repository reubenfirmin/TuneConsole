"""Record actual worker runs in the application's single execution ledger."""
import asyncio
import logging
import time
import threading
from collections import deque
from contextlib import contextmanager
from uuid import uuid4

from yt_playlist.core.work_budget import WorkClosing
from yt_playlist.core.work_errors import WorkBudgetExceeded
from yt_playlist.core.worker_phases import Execution, WorkerClock, _RUNNING

log = logging.getLogger(__name__)
PHASE_FLUSH_INTERVAL_S = 5.0


class WorkerExecutions:
    def __init__(self, ledger, *, now=time.time, monotonic=time.monotonic,
                 phase_flush_interval=PHASE_FLUSH_INTERVAL_S, phase_clock=None):
        self.phase_clock = phase_clock or WorkerClock(monotonic)
        self.ledger, self.now, self.monotonic = ledger, now, self.phase_clock.monotonic
        self.phase_flush_interval = phase_flush_interval
        self._lock, self._flush_lock = self.phase_clock.lock, threading.Lock()
        self._origin_at, self._origin = now(), self.monotonic()
        self._session, self._sequence = uuid4().hex, 0
        self._provisional = 0
        self._history, self._pending = deque(), deque()

    def _at(self, tick):
        return self._origin_at + (tick - self._origin)

    def _snapshot(self, tick, identity):
        window, jobs, timeline = self.phase_clock.snapshot(tick)
        return dict(kind='phases', id=identity, started_at=self._at(window),
                    finished_at=self._at(tick), jobs=jobs, timeline=timeline)

    def observe(self, *, force=False):
        """Retain a complete observation, including concurrent and idle time.

        Reader boundaries call this outside the writer grant. A window stays
        live until we know which overlapping polls actually did work.
        Flushes are coalesced to `phase_flush_interval` seconds unless forced,
        while live/in-memory timings stay exact.
        """
        with self._lock:
            tick = self.monotonic()
            if not force and (self._provisional or tick - self.phase_clock.observed < self.phase_flush_interval):
                return
            record = self._snapshot(tick, f'{self._session}:{self._sequence + 1}')
            if not force and not record['jobs']:
                self.phase_clock.coalesce_idle()
                return
            self.phase_clock.flushed(tick)
            self._sequence += 1
            self._history.append(record)
            self._pending.append(record)
            cutoff = self._at(tick) - 3600
            for records in (self._history, self._pending):
                while records and records[0]['finished_at'] < cutoff:
                    records.popleft()
        # Never hold the measurement lock during file I/O on another reader.
        with self._flush_lock:
            while True:
                with self._lock:
                    if not self._pending:
                        break
                    record = self._pending[0]
                try:
                    self.ledger.append(record)
                except Exception:
                    log.exception('Unable to record worker phases')
                    break
                with self._lock:
                    if self._pending and self._pending[0] is record:
                        self._pending.popleft()

    def timings(self):
        """Combine retained observations and one coherent live snapshot."""
        _, retained = self.ledger.audit(lambda: self._at(self.monotonic()))
        records = {row['id']: row for row in retained}
        with self._lock:
            tick = self.monotonic()
            records.update((row['id'], row) for row in self._history)
            records['live'] = self._snapshot(tick, 'live')
            return self._at(tick), tuple(records.values())

    @contextmanager
    def track(self, job, *, provisional=False):
        job = getattr(job, 'value', job)
        running = _RUNNING.get()
        # A direct job call and its scheduler can share this boundary safely.
        for controller, key, execution in running:
            if controller is self and key == job:
                yield execution
                return
        execution = Execution(provisional=provisional)
        if provisional:
            with self._lock:
                self._provisional += 1
        started_at, started = self.now(), self.monotonic()
        parent = running[-1] if running else None
        previous = parent[0].phase_clock.transition(parent[2], parent[1], None) if parent else None
        token = _RUNNING.set((*running, (self, job, execution)))
        try:
            self.phase_clock.transition(execution, job, 'read')
            yield execution
        except (WorkClosing, asyncio.CancelledError, KeyboardInterrupt):
            execution.status = 'cancelled'
            raise
        except WorkBudgetExceeded:
            execution.status = 'deferred'
            raise
        except BaseException:
            execution.status = 'failed'
            raise
        finally:
            try:
                finished_at, duration = self.now(), max(0., self.monotonic() - started)
                with self._lock:
                    self.phase_clock.transition(execution, job, None)
                    if provisional:
                        self._provisional -= 1
                self.observe()
                if parent:
                    parent[0].phase_clock.transition(parent[2], parent[1], previous)
                record = dict(job=job, started_at=started_at, finished_at=finished_at,
                              duration=duration,
                              status=str(execution.status), result=str(execution.result)[:240])
                if execution.record:
                    self.ledger.append(record)
            except Exception:
                # A diagnostic write must never replace the worker's result or exception.
                log.exception('Unable to record worker execution: %s', job)
            finally:
                _RUNNING.reset(token)

    def run(self, job, target, *args, outcome=None, skip_empty=False, **kwargs):
        with self.track(job, provisional=bool(skip_empty)) as execution:
            try:
                result = target(*args, **kwargs)
            finally:
                # Existing job controllers sometimes handle failure themselves.
                if outcome is not None:
                    self._complete(execution, outcome)
            if outcome is None:
                self._complete(execution, lambda: result)
            if skip_empty and not result:
                execution.record = False
            return result

    @staticmethod
    def _complete(execution, outcome):
        try:
            execution.completed(outcome())
        except Exception:
            log.exception('Unable to describe worker outcome')

    def records(self):
        return self.ledger.records()

    def audit_snapshot(self):
        """Return runs, current monotonic/wall tick, and retained phases from a single ledger audit."""
        runs, retained = self.ledger.audit(lambda: self._at(self.monotonic()))
        records = {row['id']: row for row in retained}
        with self._lock:
            tick = self.monotonic()
            records.update((row['id'], row) for row in self._history)
            records['live'] = self._snapshot(tick, 'live')
            return runs, self._at(tick), tuple(records.values())

    def audit_records(self):
        runs, _ = self.ledger.audit(lambda: self._at(self.monotonic()))
        return runs
