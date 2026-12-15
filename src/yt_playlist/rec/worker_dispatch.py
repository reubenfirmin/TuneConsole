"""Serialized job dispatch over feature commands and scheduler-owned retry state."""
from yt_playlist.core.activity import WorkClosing
from yt_playlist.rec.worker_queue import Job


class PendingDispatch:
    def __init__(self, retry, commands, *, lock, checkpoint, schedule, clock, logger, execute=None):
        self.retry, self.commands = retry, commands
        self.lock = lock
        self.checkpoint, self.schedule = checkpoint, schedule
        self.clock, self.logger = clock, logger
        self.execute = execute or (lambda job, target, *args, **kwargs: target(*args, **kwargs))

    def capture_due(self):
        self.checkpoint()
        # Return the maintenance slice to the coordinator so its evidence turn
        # can run. Never drain observations from inside retention or start a
        # second projector; the journal owns their ordering and retry.
        return self.commands.observations_pending()

    def _call(self, job, target, *args, message, on_error=None, **kwargs):
        try:
            return True, self.execute(job, target, *args, **kwargs)
        except WorkClosing:
            raise
        except Exception:
            if on_error is not None:
                on_error()
            else:
                self.logger.warning(message, exc_info=True)
            return False, None

    def _fail(self, state, message, *, locked=False, log_backoff=False):
        def handle():
            if locked:
                with self.lock:
                    backoff = state.failed(self.clock())
            else:
                backoff = state.failed(self.clock())
            if log_backoff:
                self.logger.warning(message, backoff, exc_info=True)
            else:
                self.logger.warning(message, exc_info=True)
        return handle

    def _due_or_defer(self, job):
        state = self.retry[job]
        if state.due(self.clock()):
            return state
        with self.lock:
            state.dirty = True
        return None

    def taste(self, batch):
        if not batch.pop(Job.TASTE, False):
            return
        state = self._due_or_defer(Job.TASTE)
        if state is None:
            return
        now = self.clock()
        state.started(now)
        # Confirmed ratings have now been projected. Current preferences must publish
        # before model fitting, collection cleanup or Home producers; none of those
        # is a prerequisite for learning a Like. History receives one resumable page.
        ok, more = self._call(
            Job.TASTE, self.commands.taste,
            message='Taste preparation failed; retaining published preferences',
            on_error=self._fail(state, 'Taste preparation failed; retaining published preferences'),
        )
        if ok:
            state.succeeded(now, cooldown=5 if more else 30)

    def groups(self):
        self.execute(Job.GROUPS, self.commands.groups)

    def steps(self, batch):
        """Execute one detached batch, yielding between domain operations."""
        full = Job.FULL in batch
        self.taste(batch)
        yield
        if Job.EVIDENCE_STORAGE in batch:
            state = self.retry[Job.EVIDENCE_STORAGE]
            state.retry_at = self.clock() + 300
            def _evidence_error():
                state.retry_at = self.clock() + 5
                self.logger.warning('Listening evidence maintenance failed', exc_info=True)
            ok, result = self._call(
                Job.EVIDENCE_STORAGE, self.commands.evidence, should_yield=self.capture_due,
                message='Listening evidence maintenance failed', on_error=_evidence_error,
            )
            if ok and result and result.get('deferred'):
                state.retry_at = self.clock() + 5
            yield
        if Job.RETENTION in batch:
            state = self.retry[Job.RETENTION]
            state.retry_at = float('inf')
            ok, next_at = self._call(
                Job.RETENTION, self.commands.retention,
                message='Retention maintenance failed; continuing other preparation',
                on_error=self._fail(state, 'Retention maintenance failed; continuing other preparation'),
            )
            if ok:
                state.retry_at = next_at
            yield
        if full and self.clock() < self.retry[Job.FULL].retry_at:
            self.retry[Job.FULL].dirty = True
            full = False
        if Job.RATINGS in batch:
            ok, changed = self._call(
                Job.RATINGS, self.commands.ratings,
                message='rating subject update failed',
            )
            if ok and changed:
                # A previously unresolved video may acquire its recording here.
                # Learn that evidence on the next serial pass.
                self.schedule(full=False, taste=True)
            yield
        if Job.PREPARE in batch:
            state = self._due_or_defer(Job.PREPARE)
            if state is not None:
                ok, prepared = self._call(
                    Job.PREPARE, self.commands.prepare,
                    message='Content preparation failed: retry_backoff=%.1fs',
                    on_error=self._fail(state, 'Content preparation failed: retry_backoff=%.1fs',
                                        locked=True, log_backoff=True),
                )
                if ok and prepared and Job.BUNDLES not in batch:
                    self.schedule(full=False, bundles=True)
            yield
        if full:
            state = self.retry[Job.FULL]
            try:
                due = self.commands.full_due()
            except WorkClosing:
                raise
            except Exception:
                backoff = state.failed(self.clock())
                self.logger.warning('rec worker rebuild failed: retry_backoff=%.1fs', backoff, exc_info=True)
                due = False
            if not due:
                state.dirty = False
            else:
                self._call(
                    Job.FULL, self.commands.rebuild,
                    message='rec worker rebuild failed: retry_backoff=%.1fs',
                    on_error=self._fail(state, 'rec worker rebuild failed: retry_backoff=%.1fs', log_backoff=True),
                )
            yield
        # Pool repair has its own inputs and retry clock. A failed model
        # fit must not discard this detached work or its completed inputs.
        if Job.BUNDLES in batch:
            self.execute(Job.BUNDLES, self.commands.bundles)
            yield
        for job, name in ((Job.TRENDS, 'trends'), (Job.CLEANUP, 'cleanup'),
                          (Job.ANALYTICS, 'analytics'), (Job.MODEL_HEALTH, 'model_health'),
                          (Job.LIBRARY_TASTE, 'library_taste'), (Job.ECLECTICISM, 'eclecticism')):
            if job in batch:
                self.commands.projection(name)
                yield
        if Job.HOME in batch:
            state = self.retry[Job.HOME]
            if self.clock() >= state.retry_at:
                state.started(self.clock())
                def _run_home():
                    dirty = self.commands.home()
                    if dirty:
                        state.deferred(self.clock())
                    else:
                        state.succeeded()
                    self.commands.poll_tv()
                self._call(
                    Job.HOME, _run_home,
                    message='Home preparation failed; retaining previous collections',
                    on_error=self._fail(state, 'Home preparation failed; retaining previous collections', locked=True),
                )
            else:
                with self.lock:
                    state.dirty = True
            yield
        if Job.CHOICES in batch:
            state = self.retry[Job.CHOICES]
            state.started(self.clock())
            ok, changed = self._call(
                Job.CHOICES, self.commands.choices,
                message='Daily listening evaluation failed; retaining previous report',
                on_error=self._fail(state, 'Daily listening evaluation failed; retaining previous report'),
            )
            if ok:
                if changed:
                    self.schedule(full=False, bundles=True, home=True)
                state.succeeded()
            yield
        if Job.ARTWORK in batch:
            self._call(Job.ARTWORK, self.commands.artwork, batch[Job.ARTWORK],
                       message='Artist image repair failed')
            yield
        if Job.STORIES in batch:
            self.retry[Job.STORIES].attempted_at = self.clock()
            ok, more = self._call(
                Job.STORIES, self.commands.stories,
                message='Story preparation failed; retaining previous stories',
            )
            if ok and more:
                self.schedule(full=False, stories=True)
            yield
        if Job.TV in batch:
            state = self.retry[Job.TV]
            if self.clock() >= state.retry_at:
                state.started(self.clock())
                ok, result = self._call(
                    Job.TV, self.commands.tv,
                    message='TV preparation failed; retaining previous videos',
                    on_error=self._fail(state, 'TV preparation failed; retaining previous videos'),
                )
                if ok:
                    more, needs_fill = result
                    if not more:
                        state.succeeded()
                    elif needs_fill and state.deferrals == 0:
                        state.failures = 0
                        state.deferrals = 1
                        state.dirty = True
                        state.retry_at = min(state.retry_at, state.attempted_at + 5)
                    else:
                        state.failures = 0
                        state.deferred(self.clock())
            yield
