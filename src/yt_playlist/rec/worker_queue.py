"""Recommendation job admission and coalescing. The caller holds its worker lock."""
from dataclasses import dataclass
from enum import StrEnum


class Job(StrEnum):
    RATINGS = "ratings"
    TASTE = "taste"
    PREPARE = "prepare"
    FULL = "full"
    BUNDLES = "bundles"
    TRENDS = "trends"
    CLEANUP = "cleanup"
    ANALYTICS = "analytics"
    HOME = "home"
    TV = "tv"
    ARTWORK = "artwork"
    STORIES = "stories"
    EVIDENCE_STORAGE = "evidence_storage"
    RETENTION = "retention"
    CHOICES = "choices"
    GROUPS = "groups"
    MODEL_HEALTH = "model_health"
    LIBRARY_TASTE = "library_taste"
    ECLECTICISM = "eclecticism"


NON_VISIBLE_JOBS = frozenset({
    Job.EVIDENCE_STORAGE,
    Job.RETENTION,
    Job.CHOICES,
    Job.ANALYTICS,
    Job.GROUPS,
    Job.TV,
    Job.MODEL_HEALTH,
    Job.LIBRARY_TASTE,
    Job.ECLECTICISM,
    Job.TASTE,
})


@dataclass
class Retry:
    dirty: bool = False
    failures: int = 0
    retry_at: float = 0
    attempted_at: float = float("-inf")
    deferrals: int = 0
    minimum_interval: float = 0

    def started(self, now):
        self.attempted_at = now
        self.retry_at = max(self.retry_at, now + self.minimum_interval)

    def failed(self, now, *, base=1, cap=30, exponent_cap=5):
        self.failures += 1
        backoff = min(cap, base * 2 ** min(self.failures - 1, exponent_cap))
        self.retry_at = max(self.attempted_at + self.minimum_interval, now + backoff)
        self.dirty = True
        return backoff

    def succeeded(self):
        self.failures = 0
        self.deferrals = 0
        self.retry_at = max(0, self.attempted_at + self.minimum_interval)
        self.dirty = False

    def deferred(self, now):
        """Source churn is retriable, but must not become a continuous calculation loop."""
        self.deferrals += 1
        self.retry_at = max(self.retry_at, self.attempted_at + self.minimum_interval,
                            now + min(60, 5 * 2 ** min(self.deferrals - 1, 4)))
        self.dirty = True


class PendingJobs:
    def __init__(self):
        self.pending = {}
        self.retry = {job: Retry() for job in Job}
        # Retry limits apply within a scheduled grooming pass.
        for job in (Job.FULL, Job.GROUPS):
            self.retry[job].minimum_interval = 60
        from yt_playlist.rec.candidate_refresh import CHECK_INTERVAL_S
        self.retry[Job.BUNDLES].minimum_interval = CHECK_INTERVAL_S
        self.retry[Job.PREPARE].minimum_interval = 5
        self.retry[Job.TV].minimum_interval = 60
        self.retry[Job.TASTE].minimum_interval = 5

    def __bool__(self):
        return bool(self.pending)

    @property
    def visible(self):
        """Measurements, summaries and shadow groups do not show a model refresh."""
        return any(job not in NON_VISIBLE_JOBS for job in self.pending)

    def has(self, job: Job):
        return job in self.pending

    def merge(self, job: Job, payload=True):
        """Flags coalesce and artwork caps at 40."""
        if job == Job.ARTWORK:
            values = set(self.pending.get(job, ()))
            values.update(list(payload)[:40])
            values = set(sorted(values)[:40])
            if values:
                self.pending[job] = values
        else:
            self.pending[job] = True
        return True

    def drain(self):
        """Detach one ordered pass. Arrivals during execution belong to the next pass."""
        batch = {}
        for job in Job:
            if job not in self.pending:
                continue
            payload = self.pending.pop(job)
            if job == Job.ARTWORK:
                selected = sorted(payload)[:3]
                remaining = payload - set(selected)
                if remaining:
                    self.pending[job] = remaining
                payload = selected
            batch[job] = payload
        if Job.HOME in batch:
            self.retry[Job.HOME].dirty = False
        return batch

    def cancel(self):
        self.pending.clear()
        for state in self.retry.values():
            state.dirty = False
