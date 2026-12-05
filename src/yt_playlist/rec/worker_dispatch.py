"""Serialized job dispatch over feature commands and scheduler-owned retry state."""
from yt_playlist.core.activity import WorkClosing
from yt_playlist.rec.worker_queue import Job


class PendingDispatch:
    def __init__(self, jobs, commands, *, stop, lock, checkpoint,
                 schedule, active, running, clock, logger, execute=None):
        self.jobs, self.commands = jobs, commands
        self.stop, self.lock = stop, lock
        self.checkpoint, self.schedule = checkpoint, schedule
        self.active, self.running, self.clock, self.logger = active, running, clock, logger
        self.execute = execute or (lambda job, target, *args, **kwargs: target(*args, **kwargs))

    def capture_due(self):
        self.checkpoint()
        # Return the maintenance slice to the coordinator so its evidence turn
        # can run. Never drain observations from inside retention or start a
        # second projector; the journal owns their ordering and retry.
        return self.commands.observations_pending()

    def taste(self, batch):
        if not batch.pop(Job.TASTE, False):
            return
        state = self.jobs.retry[Job.TASTE]
        state.started(self.clock())
        try:
            # Confirmed ratings have now been projected. Current preferences
            # must publish before model fitting, collection cleanup or Home
            # producers; none of those is a prerequisite for learning a Like.
            # History receives only one resumable page in this pass.
            more = self.execute(Job.TASTE, self.commands.taste)
            state.succeeded()
            state.retry_at = self.clock() + (5 if more else 30)
        except WorkClosing:
            raise
        except Exception:
            state.failed(self.clock(), base=5, cap=30)
            self.logger.warning('Taste preparation failed; retaining published preferences', exc_info=True)

    def steps(self):
        """Yield between domain operations; the coordinator owns execution time."""
        while not self.stop.is_set():
            with self.lock:
                if not self.jobs:
                    self.running(False)
                    return
                batch = self.jobs.drain()
                self.active(any(job not in {Job.EVIDENCE_STORAGE, Job.RETENTION,
                    Job.CHOICES, Job.ANALYTICS, Job.GROUPS, Job.TV, Job.MODEL_HEALTH, Job.LIBRARY_TASTE, Job.TASTE}
                    for job in batch))
            full = Job.FULL in batch
            retirement = self.commands.retirement_pending()
            if not retirement:
                self.taste(batch)
            yield
            try:
                self.commands.cleanup(batch)
            except WorkClosing:
                raise
            except Exception:
                self.commands.cleanup_failed()
                with self.lock:
                    for job, payload in batch.items():
                        if job != Job.RETENTION:
                            self.jobs.merge(job, payload)
                    self.jobs.pending.pop(Job.RETENTION, None)
                    self.jobs.retry[Job.RETENTION].failed(self.clock(), base=5, cap=300)
                    self.active(False)
                    self.running(False)
                self.logger.warning('Recommendation cleanup will retry before preparation', exc_info=True)
                return
            yield
            if Job.EVIDENCE_STORAGE in batch:
                state = self.jobs.retry[Job.EVIDENCE_STORAGE]
                state.retry_at = self.clock() + 300
                try:
                    result = self.execute(Job.EVIDENCE_STORAGE, self.commands.evidence, should_yield=self.capture_due)
                    if result and result.get('deferred'):
                        state.retry_at = self.clock() + 5
                except WorkClosing:
                    raise
                except Exception:
                    state.retry_at = self.clock() + 5
                    self.logger.warning('Listening evidence maintenance failed', exc_info=True)
                yield
            if Job.RETENTION in batch:
                state = self.jobs.retry[Job.RETENTION]
                state.retry_at = float('inf')
                state.retry_at = self.execute(Job.RETENTION, self.commands.retention)
                yield
            if full and self.clock() < self.jobs.retry[Job.FULL].retry_at:
                self.jobs.retry[Job.FULL].dirty = True
                full = False
            if Job.RATINGS in batch:
                try:
                    changed = self.execute(Job.RATINGS, self.commands.ratings)
                    if changed:
                        # A previously unresolved video may acquire its recording
                        # here. Learn that evidence on the next serial pass.
                        self.schedule(full=False, taste=True)
                except WorkClosing:
                    raise
                except Exception:
                    self.logger.warning('rating subject update failed', exc_info=True)
                yield
            if retirement:
                self.taste(batch)
            try:
                if Job.PREPARE in batch:
                    prepared = self.execute(Job.PREPARE, self.commands.prepare)
                    if prepared and Job.BUNDLES not in batch:
                        self.schedule(full=False, bundles=True)
                    yield
                if full and not self.commands.full_due():
                    self.jobs.retry[Job.FULL].dirty = False
                    full = False
                if full:
                    self.execute(Job.FULL, self.commands.rebuild)
                yield
            except WorkClosing:
                raise
            except Exception:
                backoff = self.jobs.retry[Job.FULL].failed(self.clock(), base=2, exponent_cap=4)
                self.logger.warning('rec worker rebuild failed: retry_backoff=%.1fs', backoff, exc_info=True)
            # Pool repair has its own inputs and retry clock. A failed model
            # fit must not discard this detached work or its completed inputs.
            if Job.BUNDLES in batch:
                self.execute(Job.BUNDLES, self.commands.bundles)
                yield
            for job, name in ((Job.TRENDS, 'trends'), (Job.CLEANUP, 'cleanup'),
                              (Job.ANALYTICS, 'analytics'), (Job.MODEL_HEALTH, 'model_health'),
                              (Job.LIBRARY_TASTE, 'library_taste')):
                if job in batch:
                    self.commands.projection(name)
                    yield
            if Job.HOME in batch:
                try:
                    state = self.jobs.retry[Job.HOME]
                    state.attempted_at = self.clock()
                    dirty = self.execute(Job.HOME, self.commands.home)
                    with self.lock:
                        state.dirty |= dirty
                    self.commands.poll_tv()
                except WorkClosing:
                    raise
                except Exception:
                    with self.lock:
                        self.jobs.retry[Job.HOME].dirty = True
                    self.logger.warning('Home preparation failed; retaining previous collections', exc_info=True)
                yield
            if Job.CHOICES in batch:
                state = self.jobs.retry[Job.CHOICES]
                state.started(self.clock())
                try:
                    if self.execute(Job.CHOICES, self.commands.choices):
                        self.schedule(full=False, bundles=True, home=True)
                    state.succeeded()
                except WorkClosing:
                    raise
                except Exception:
                    state.failed(self.clock(), base=60, cap=3600)
                    self.logger.warning('Daily listening evaluation failed; retaining previous report', exc_info=True)
                yield
            if Job.ARTWORK in batch:
                try:
                    self.execute(Job.ARTWORK, self.commands.artwork, batch[Job.ARTWORK])
                except WorkClosing:
                    raise
                except Exception:
                    self.logger.warning('Artist image repair failed', exc_info=True)
                yield
            if Job.STORIES in batch:
                try:
                    self.jobs.retry[Job.STORIES].attempted_at = self.clock()
                    if self.execute(Job.STORIES, self.commands.stories):
                        self.schedule(full=False, stories=True)
                except WorkClosing:
                    raise
                except Exception:
                    self.logger.warning('Story preparation failed; retaining previous stories', exc_info=True)
                yield
            if Job.TV in batch:
                state = self.jobs.retry[Job.TV]
                if self.clock() >= state.retry_at:
                    state.started(self.clock())
                    try:
                        more, needs_fill = self.execute(Job.TV, self.commands.tv)
                        state.succeeded()
                        state.dirty = more
                        if more and needs_fill:
                            state.retry_at = min(state.retry_at, state.attempted_at + 5)
                    except WorkClosing:
                        raise
                    except Exception:
                        state.failed(self.clock(), base=60, cap=3600)
                        self.logger.warning('TV preparation failed; retaining previous videos', exc_info=True)
                yield
            if Job.GROUPS in batch:
                self.active(False)
                self.execute(Job.GROUPS, self.commands.groups)
                yield
            self.active(False)
        self.running(False)
