"""Guarded TV preparation with explicit snapshot, publication and worker ports."""
from threading import Condition, RLock

from yt_playlist.core.activity import check_cancellable_work, WorkBudgetExceeded, WorkClosing
from yt_playlist.core.worker_coordinator import finalizer


class TVPreparation:
    """Publish preparation outcomes through the installed storage owner."""
    def __init__(self, repository):
        self.repository = repository

    def state(self):
        return self.repository.state()

    @finalizer
    def record(self, failed, now):
        self.repository.record(failed, now)

    def draw(self):
        return self.repository.draw()

    @finalizer
    def record_draw(self, videos):
        self.repository.record_draw(videos)

    def tuning(self):
        return self.repository.tuning()

    @finalizer
    def save_tuning(self, genres, until):
        self.repository.save_tuning(genres, until)

    @finalizer
    def clear_tuning(self):
        self.repository.clear_tuning()


class TVPoolPreparation:
    def __init__(self, *, snapshot, cached, requested, publish, record, prepare, expiry, tuning,
                 max_age, retry_seconds, candidate_head=None, filter_payload=None, current_expiry=None):
        self.snapshot, self.cached, self.requested = snapshot, cached, requested
        self.publish, self.record, self.prepare = publish, record, prepare
        self.expiry, self.tuning = expiry, tuning
        self.max_age, self.retry_seconds = max_age, retry_seconds
        self.candidate_head = candidate_head or (lambda: None)
        self.filter_payload = filter_payload
        self.current_expiry = current_expiry
        self.complete = None
        self.lock = RLock()
        self._running = False
        self._ready = Condition(self.lock)

    def due(self, now):
        with self.lock:
            complete = self.complete
        if complete is None:
            return True
        pool, at, expires, requested, head, suppression_expiry = complete
        current_suppression = self.current_expiry(now) if self.current_expiry is not None else suppression_expiry
        return (not at <= now < expires or not 0 <= now - pool['at'] < self.max_age()
                or requested != self.requested() or self.cached() != pool
                or head != self.candidate_head()
                or current_suppression != suppression_expiry)

    def step(self, client, now):
        check_cancellable_work()
        with self.lock:
            while self._running:
                self._ready.wait(timeout=0.05)
                check_cancellable_work()
            self._running = True
        try:
            if not self.due(now):
                return False
            with self.lock:
                self.complete = None
            requested, previous = self.requested(), self.cached()
            head = self.candidate_head()
            pool = previous
            try:
                with self.snapshot() as snapshot:
                    expiry, tuning_left = self.expiry(snapshot.store, now), self.tuning(snapshot.store, now)

                    def publish(payload, *, require_items=False):
                        nonlocal pool
                        written = payload
                        applied = False
                        def write():
                            nonlocal written, applied
                            if self.cached() != previous:
                                raise WorkBudgetExceeded('TV output changed during preparation')
                            written = (self.filter_payload(payload, now)
                                       if self.filter_payload is not None else payload)
                            if require_items and not written.get('items'):
                                return
                            self.publish(written, now)
                            applied = True
                        published = snapshot.publish(write) and applied
                        if published:
                            pool = written
                        return published

                    more = self.prepare(snapshot.store, client, now, previous or {}, publish)
                if not more and pool is not None:
                    live_expiry = self.current_expiry(now) if self.current_expiry is not None else expiry
                    expires = min(pool.get('retry_at', pool['at'] + self.retry_seconds()), pool['at'] + self.max_age())
                    if live_expiry is not None:
                        expires = min(expires, live_expiry)
                    if tuning_left:
                        expires = min(expires, now + tuning_left)
                    with self.lock:
                        self.complete = pool, now, expires, requested, head, live_expiry
            except (WorkBudgetExceeded, WorkClosing):
                raise
            except Exception:
                self.record(True, now)
                raise
            self.record(False, now)
            return more or requested != self.requested()
        finally:
            with self.lock:
                self._running = False
                self._ready.notify_all()
