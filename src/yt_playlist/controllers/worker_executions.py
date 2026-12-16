"""Record actual worker runs in the application's single execution ledger."""
import asyncio
import logging
import time
import threading
from collections import deque
from contextlib import contextmanager
from uuid import uuid4

from yt_playlist.controllers.worker_timing import _union
from yt_playlist.core.work_budget import WorkClosing
from yt_playlist.core.work_errors import WorkBudgetExceeded
from yt_playlist.core.worker_phases import (
    Execution, _RUNNING, waiting_for_publication, worker_phase, worker_publication,
)

log = logging.getLogger(__name__)
PHASE_FLUSH_INTERVAL_S = 5.0


class WorkerExecutions:
    def __init__(self, ledger, *, now=time.time, monotonic=time.monotonic,
                 phase_flush_interval=PHASE_FLUSH_INTERVAL_S):
        self.ledger, self.now, self.monotonic = ledger, now, monotonic
        self.phase_flush_interval = phase_flush_interval
        self._lock, self._flush_lock = threading.RLock(), threading.Lock()
        self._origin_at, self._origin = now(), monotonic()
        self._observed = self._origin
        self._session, self._sequence = uuid4().hex, 0
        self._active, self._closed = {}, []
        self._provisional_ids = set()
        self._history, self._pending = deque(), deque()

    def _at(self, tick):
        return self._origin_at + max(0., tick - self._origin)

    def _switch(self, execution, job, phase):
        with self._lock:
            tick = self.monotonic()
            current = self._active.get(id(execution))
            if phase == (current['phase'] if current else None):
                return phase
            previous = self._active.pop(id(execution), None)
            if previous and tick > previous['start']:
                self._closed.append({**previous, 'end': tick})
            if phase:
                self._active[id(execution)] = dict(exec_id=id(execution), job=job, phase=phase, start=tick)
            return previous['phase'] if previous else None

    def _discard(self, execution):
        with self._lock:
            exec_id = id(execution)
            self._active.pop(exec_id, None)
            self._closed = [entry for entry in self._closed if entry.get('exec_id') != exec_id]

    def _snapshot(self, tick, identity, *, include_provisional=True):
        intervals, jobs = {'read': [], 'finalize': []}, {}
        read_span, fin_span = None, None
        for phase in (*self._closed, *self._active.values()):
            if not include_provisional and phase.get('exec_id') in self._provisional_ids:
                continue
            start, end = max(self._observed, phase['start']), min(tick, phase.get('end', tick))
            if end <= start:
                continue
            kind = phase['phase']
            intervals[kind].append((start, end))
            if kind == 'read':
                read_span = (start, end) if read_span is None else (min(read_span[0], start), max(read_span[1], end))
            else:
                fin_span = (start, end) if fin_span is None else (min(fin_span[0], start), max(fin_span[1], end))
            job = jobs.setdefault(phase['job'], dict(read=0., finalize=0., max_finalize=None))
            job[kind] += end - start
            span_key = 'read_span' if kind == 'read' else 'finalize_span'
            prev_span = job.get(span_key)
            job[span_key] = (start, end) if prev_span is None else (min(prev_span[0], start), max(prev_span[1], end))
            if kind == 'finalize':
                call_duration = max(0., end - phase['start'])
                job['max_finalize'] = max(job['max_finalize'] or 0., call_duration)
        busy = _union(intervals['read'] + intervals['finalize'])
        finalizing = _union(intervals['finalize'])
        read = max(0., busy - finalizing)
        for stats in jobs.values():
            for span_key in ('read_span', 'finalize_span'):
                if span_key in stats:
                    s, e = stats[span_key]
                    stats[span_key] = [self._at(s), self._at(e)]
        record = dict(
            kind='phases',
            id=identity,
            started_at=self._at(self._observed),
            finished_at=self._at(tick),
            read=read,
            finalize=finalizing,
            jobs=jobs,
        )
        if read > 0 and read_span is not None:
            record['read_span'] = [self._at(read_span[0]), self._at(read_span[1])]
        if finalizing > 0 and fin_span is not None:
            record['finalize_span'] = [self._at(fin_span[0]), self._at(fin_span[1])]
        return record

    def observe(self, *, force=False):
        """Retain a complete observation, including concurrent and idle time.

        Reader boundaries call this outside the writer grant. One record holds
        the coverage interval and every active phase, so a crash cannot turn an
        unfinished concurrent reader into fabricated historical idle time.
        Flushes are coalesced to `phase_flush_interval` seconds unless forced,
        while live/in-memory timings stay exact.
        """
        with self._lock:
            tick = max(self._observed, self.monotonic())
            if not force and tick - self._observed < self.phase_flush_interval:
                return
            if not force and not self._closed and not self._active:
                self._observed = tick
                return
            record = self._snapshot(tick, f'{self._session}:{self._sequence + 1}',
                                    include_provisional=force)
            if not force and not record['jobs']:
                if not self._provisional_ids:
                    self._observed = tick
                    self._closed.clear()
                return
            self._sequence += 1
            self._observed = tick
            if force or not self._provisional_ids:
                self._closed.clear()
            else:
                self._closed = [entry for entry in self._closed if entry.get('exec_id') in self._provisional_ids]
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
            tick = max(self._observed, self.monotonic())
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
        exec_id = id(execution)
        if provisional:
            with self._lock:
                self._provisional_ids.add(exec_id)
        started_at, started = self.now(), self.monotonic()
        parent = running[-1] if running else None
        previous = parent[0]._switch(parent[2], parent[1], None) if parent else None
        token = _RUNNING.set((*running, (self, job, execution)))
        try:
            self._switch(execution, job, 'read')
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
                if provisional:
                    execution.provisional = False
                    with self._lock:
                        self._provisional_ids.discard(exec_id)
                if execution.record:
                    self._switch(execution, job, None)
                    self.observe()
                else:
                    self._discard(execution)
                if parent:
                    parent[0]._switch(parent[2], parent[1], previous)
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
            tick = max(self._observed, self.monotonic())
            records.update((row['id'], row) for row in self._history)
            records['live'] = self._snapshot(tick, 'live')
            return runs, self._at(tick), tuple(records.values())

    def audit_records(self):
        runs, _ = self.ledger.audit(lambda: self._at(self.monotonic()))
        return runs
