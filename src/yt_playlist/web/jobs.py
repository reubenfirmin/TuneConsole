"""In-memory registry of background sync jobs, streamed to the browser over SSE."""
import itertools
import threading
import time
from collections import OrderedDict, deque

from yt_playlist.providers import waterfall
from yt_playlist.core.activity import activity_for


def run_library_sync(ctx, job, *, automatic=False, retry_now=False, max_age_s=86400):
    """Run through the coordinator; publish terminal state after error handling."""
    from yt_playlist.library.sync_composition import commands
    return commands(ctx).run(job, automatic=automatic, retry_now=retry_now, max_age_s=max_age_s)


def start_library_sync(ctx):
    """Queue a manual sync on the same coordinator as automatic sync and workers."""
    from yt_playlist.library.sync_composition import commands
    return commands(ctx).start()


def start_playlist_enrichment(ctx, playlist_id):
    """Start or rejoin a playlist waterfall, shared by creation and the manual enrich action."""
    return waterfall.start_or_rejoin_enrichment(ctx.jobs, ctx.store, ctx.logger,
        lambda target: activity_for(ctx).start_worker(target, worker='playlist_enrichment'), playlist_id=playlist_id)


def start_fresh_pool(ctx, parameters):
    """Build a requested cold pool off the request thread; repeated clicks rejoin the same job."""
    job, created = ctx.jobs.create_or_rejoin("fresh_pool", parameters)
    if not created:
        return job

    def run():
        from yt_playlist.library.pool_composition import builds
        try:
            result = builds(ctx).fresh(parameters, lambda text: job.events.append({'text': text}))
            job.result, job.outcome = result.result, result.outcome
            job.error, job.validation_code = result.error, result.validation_code
        except Exception as e:  # noqa: BLE001
            ctx.logger.warning('Fresh pool dispatch failed', exc_info=True)
            job.error = str(e) or type(e).__name__
            job.outcome = 'failed'
        finally:
            job.done = job.outcome != 'waiting'

    try:
        activity_for(ctx).start_worker(run, worker='fresh_pool', outcome=lambda: job)
    except BaseException as exc:
        job.error = str(exc) or type(exc).__name__
        job.outcome = 'failed'
        job.done = True
        raise
    return job


def start_library_pool(ctx, parameters, exclude_keys):
    """Prepare an unfilled library lane without doing ranking on the page request."""
    job, created = ctx.jobs.create_or_rejoin("library_pool", parameters)
    if not created:
        return job
    job.exclude_keys = exclude_keys

    def run():
        from yt_playlist.library.pool_composition import builds
        try:
            result = builds(ctx).library(parameters, lambda text: job.events.append({'text': text}))
            job.result, job.outcome = result.result, result.outcome
            job.error, job.validation_code = result.error, result.validation_code
        except Exception:  # noqa: BLE001
            ctx.logger.warning("Library pool build failed", exc_info=True)
            job.error = "Couldn't prepare this mix just now. Try again."
        finally:
            job.done = True

    activity_for(ctx).start_worker(run, worker='library_pool', outcome=lambda: job)
    return job


class EventLog:
    """Bounded progress with absolute cursors; eviction never renumbers surviving events."""
    def __init__(self, limit=1000):
        if limit < 1:
            raise ValueError("Event retention must be positive")
        self._events = deque(maxlen=limit)
        self._next = 0
        self._lock = threading.Lock()

    def append(self, event):
        with self._lock:
            self._next += 1
            self._events.append(event)

    def __len__(self):
        with self._lock:
            return len(self._events)

    def __getitem__(self, index):
        with self._lock:
            return self._events[index]

    def since(self, cursor):
        with self._lock:
            first = self._next - len(self._events)
            cursor = min(cursor, self._next)
            skipped = max(0, first - cursor)
            return skipped, [(first + i + 1, event) for i, event in enumerate(self._events)
                             if first + i >= cursor]

    @property
    def position(self):
        with self._lock:
            return self._next


class SyncJob:
    def __init__(self, job_id, kind=None, *, on_done=None, event_limit=1000):
        self.id = job_id
        self.kind = kind      # "library" for a full/plays library sync; None for enrichment jobs
        self.events = EventLog(event_limit)
        self._done = False
        self._on_done = on_done
        self.error = None
        self.validation_code = None
        self.outcome = None
        self.result = None
        self.playlist_id = None   # set for playlist enrichment jobs, so a refreshed page can rejoin
        self.album_browse = None  # set for album enrichment jobs (browse_id scope) instead
        self.source = None        # enrichment source (musicbrainz / lastfm / discogs)
        self.parameters = None    # immutable request parameters for an on-demand pool build
        self.exclude_keys = []    # sibling mixes visible when a library pool was requested

    @property
    def done(self):
        return self._done

    @done.setter
    def done(self, value):
        if value and not self._done:
            self._done = True
            if self._on_done:
                self._on_done(self)


class SyncJobs:
    """Retain at most 100 completed results for one hour, plus every active job."""
    def __init__(self, *, completed_limit=100, completed_ttl=3600, event_limit=1000,
                 clock=time.monotonic):
        if completed_limit < 0 or completed_ttl < 0:
            raise ValueError("Completed job retention must be nonnegative")
        self._jobs = {}
        self._active = {}
        self._completed = OrderedDict()
        self._completed_limit = completed_limit
        self._completed_ttl = completed_ttl
        self._event_limit = event_limit
        self._clock = clock
        self._counter = itertools.count(1)
        self._lock = threading.Lock()

    def _prune(self):
        now = self._clock()
        while self._completed:
            job_id, finished_at = next(iter(self._completed.items()))
            if (len(self._completed) <= self._completed_limit
                    and now - finished_at < self._completed_ttl):
                break
            self._completed.pop(job_id)
            self._jobs.pop(job_id, None)

    def _finish(self, job):
        with self._lock:
            self._active.pop(job.id, None)
            self._completed[job.id] = self._clock()
            self._prune()

    def _create(self, kind):
        self._prune()
        job = SyncJob(next(self._counter), kind=kind, on_done=self._finish,
                      event_limit=self._event_limit)
        self._jobs[job.id] = self._active[job.id] = job
        return job

    def create(self, kind=None) -> SyncJob:
        with self._lock:
            return self._create(kind)

    def get(self, job_id) -> "SyncJob | None":
        with self._lock:
            self._prune()
            return self._jobs.get(job_id)

    def latest(self, kind, parameters):
        with self._lock:
            self._prune()
            return next((job for job in reversed(self._jobs.values())
                         if job.kind == kind and job.parameters == parameters), None)

    def create_or_rejoin(self, kind, parameters):
        with self._lock:
            for job in reversed(self._active.values()):
                if job.kind == kind and job.parameters == parameters and not job.done:
                    return job, False
            job = self._create(kind)
            job.parameters = parameters
            return job, True

    def create_or_rejoin_playlist(self, playlist_id):
        """Reserve a fully initialized waterfall before another request can join it."""
        with self._lock:
            for job in reversed(self._active.values()):
                if job.playlist_id == playlist_id and not job.done:
                    return job, False
            job = self._create(None)
            job.playlist_id = playlist_id
            job.source = "waterfall"
            return job, True

    def create_or_rejoin_album(self, browse_id):
        """An interrupted start receipt must not admit another album waterfall."""
        with self._lock:
            for job in reversed(self._active.values()):
                if job.album_browse == browse_id and not job.done:
                    return job, False
            job = self._create(None)
            job.album_browse = browse_id
            job.source = "waterfall"
            return job, True

    def has_active(self) -> bool:
        with self._lock:
            return bool(self._active)

    def find_active_library(self) -> "SyncJob | None":
        """The most recent still-running library sync, so the dashboard's live console can attach to
        whatever sync is in flight (the automatic background sync as well as a manual one)."""
        with self._lock:
            for job in reversed(self._active.values()):
                if job.kind == "library" and not job.done:
                    return job
        return None

    def find_active(self, playlist_id) -> "SyncJob | None":
        """The most recent still-running enrichment job for a playlist (for page-refresh rejoin)."""
        with self._lock:
            for job in reversed(self._active.values()):
                if job.playlist_id == playlist_id and not job.done:
                    return job
        return None

    def find_active_album(self, browse_id) -> "SyncJob | None":
        with self._lock:
            for job in reversed(self._active.values()):
                if job.album_browse == browse_id and not job.done:
                    return job
        return None
