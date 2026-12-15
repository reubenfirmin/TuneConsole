"""Coalesced, restart-safe scheduling for disposable listening/library summaries."""
import threading
import time
from contextlib import nullcontext
from typing import Callable

from yt_playlist.core.activity import WorkClosing
from yt_playlist.core.retry_schedule import RetrySchedule
from yt_playlist.rec.summary_inputs import DEPENDENCIES, SURFACES, input_fingerprints, inputs


class Projections:
    def __init__(self, store, now_fn, logger, *, accepting: Callable[[], bool],
                 schedule: Callable[[dict[str, bool]], bool], execute: Callable,
                 worker_run=None, monotonic=None):
        self.store, self.now_fn, self.logger = store, now_fn, logger
        self.accepting, self.schedule, self.execute = accepting, schedule, execute
        self.worker_run = worker_run or (lambda job: nullcontext())
        self.monotonic = monotonic or (lambda: time.monotonic())
        self.lock = threading.Lock()
        self.completed = {}
        self.active = set()
        self.retry: dict[str, RetrySchedule] = {}
        self.requested = set()
        self._clean_poll_key = None

    def _store_epoch(self):
        read_view = getattr(self.store, 'read_view', None)
        if callable(read_view):
            with read_view() as reader:
                db_epoch = getattr(reader, 'db_epoch', None)
                return db_epoch() if callable(db_epoch) else None
        db_epoch = getattr(self.store, 'db_epoch', None)
        return db_epoch() if callable(db_epoch) else None

    def _state(self, kind):
        return self.retry.setdefault(kind, RetrySchedule(base=2, cap=300, exponent_cap=8))

    def request(self, kind):
        with self.lock:
            self.requested.add(kind)
            self._state(kind).bypass_cooldown()
            self._clean_poll_key = None
        self.poll(kinds=(kind,))

    def failed(self, kind):
        with self.lock:
            state = self.retry.get(kind)
            return bool(state and state.failures)

    def poll(self, *, kinds=None):
        if not self.accepting():
            return
        pending = {}
        from yt_playlist.core.features import listening_charts_enabled
        resolved_kinds = tuple(kinds) if kinds is not None else tuple(
            kind for kind in SURFACES
            if (kind != 'analytics' or listening_charts_enabled())
            and (kind != 'model_health' or kind in self.requested))
        poll_key = None
        if kinds is None:
            epoch = self._store_epoch()
            if epoch is not None:
                poll_key = (epoch, int(self.now_fn() // 900), resolved_kinds)
                with self.lock:
                    if self._clean_poll_key == poll_key:
                        return
        now = self.monotonic()
        all_clean = True
        for kind, fingerprint in input_fingerprints(self.store, resolved_kinds, self.now_fn()).items():
            with self.lock:
                state = self.retry.get(kind)
                due = state is None or state.due(now)
                if kind in self.active or fingerprint != self.completed.get(kind):
                    all_clean = False
                if kind not in self.active and fingerprint != self.completed.get(kind) and due:
                    self.active.add(kind)
                    pending[kind] = True
        with self.lock:
            if kinds is None:
                self._clean_poll_key = poll_key if (all_clean and not pending and poll_key is not None) else None
        if pending:
            if not self.schedule(pending):
                with self.lock:
                    self.active.difference_update(pending)
                    self._clean_poll_key = None

    def run(self, kind):
        from yt_playlist.library import eclecticism
        from yt_playlist.rec import actions, listening_analytics, model_health, taste_analysis, trend_rollups
        result = None
        failed = False
        closing = False
        try:
            with self.worker_run(kind):
                fingerprint = inputs(self.store, kind, self.now_fn())
                target = {'trends': trend_rollups.build, 'cleanup': actions.refresh_cleanup,
                          'analytics': listening_analytics.build, 'model_health': model_health.prepare,
                          'library_taste': taste_analysis.prepare_library_summary,
                          'eclecticism': eclecticism.prepare}[kind]
                result = self.execute(kind + ' summary', target, self.store, self.now_fn())
            return result
        except WorkClosing:
            closing = True
            raise
        except Exception:
            failed = True
            self.logger.warning('%s summary failed; retaining last-good result', kind, exc_info=True)
        finally:
            with self.lock:
                self.active.discard(kind)
                if closing:
                    pass
                else:
                    now = self.monotonic()
                    state = self._state(kind)
                    if failed:
                        state.failed(now)
                        self._clean_poll_key = None
                    elif result is None:
                        # Ordinary publication deferral (for example due to a concrete
                        # destination or reset guard) is pending work, not an operational
                        # failure. Keep it discoverable without incrementing failure backoff.
                        state.deferred(now, delay=2)
                        self._clean_poll_key = None
                    else:
                        # Publication creates the previously missing proposal. Source
                        # revisions remain those captured before calculation, so a
                        # concurrent edit cannot be marked clean accidentally.
                        self.completed[kind] = (*fingerprint[:-1], True)
                        cooldown = {'analytics': 900, 'trends': 300, 'eclecticism': 900, 'library_taste': 300}.get(kind, 30)
                        state.succeeded(now, cooldown=cooldown)
