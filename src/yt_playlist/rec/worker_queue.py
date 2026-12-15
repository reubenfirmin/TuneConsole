"""Recommendation job admission and coalescing. The caller holds its worker lock."""
from enum import StrEnum

from yt_playlist.core.retry_schedule import RetrySchedule as Retry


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


_JOB_RETRY_POLICIES = {
    Job.FULL: {'minimum_interval': 60, 'base': 2, 'cap': 30, 'exponent_cap': 4},
    Job.PREPARE: {'minimum_interval': 5, 'base': 5, 'cap': 300, 'exponent_cap': 6},
    Job.BUNDLES: {'base': 5, 'cap': 300, 'exponent_cap': 6},
    Job.TASTE: {'minimum_interval': 5, 'base': 5, 'cap': 30, 'exponent_cap': 5},
    Job.RETENTION: {'base': 5, 'cap': 300, 'exponent_cap': 5},
    Job.HOME: {'minimum_interval': 60, 'base': 60, 'cap': 300, 'exponent_cap': 5, 'defer_base': 60, 'defer_cap': 300},
    Job.CHOICES: {'base': 60, 'cap': 3600, 'exponent_cap': 5},
    Job.GROUPS: {'minimum_interval': 60, 'base': 60, 'cap': 3600, 'exponent_cap': 5},
    Job.TV: {'minimum_interval': 60, 'base': 60, 'cap': 3600, 'exponent_cap': 5, 'defer_base': 60, 'defer_cap': 300},
}


class PendingJobs:
    def __init__(self):
        self.pending = {}
        self.retry = {job: Retry(**_JOB_RETRY_POLICIES.get(job, {})) for job in Job}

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
