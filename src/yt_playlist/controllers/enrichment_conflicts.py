"""Recurring conflict repair through the ordinary enrichment waterfall."""
from collections import deque

from yt_playlist.core import provider_queries
from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing
from yt_playlist.repos.metadata_observations import SubjectChanged


class EnrichmentConflicts:
    """Visit every open subject without repeatedly retrying the first failure.

    Each normal worker drain also visits one conflict or retained YouTube-year
    subject. A pass keeps its position in memory. Restarting simply starts
    another pass; provider answers and retry deadlines already persist.
    Hourly passes reuse saved answers rather than polling providers again.
    """
    def __init__(self, metadata, state, tracks, *, now, run_batch, refresh):
        self.metadata, self.state, self.tracks = metadata, state, tracks
        self.now, self.run_batch, self.refresh = now, run_batch, refresh
        self.pending = deque()
        self.next_pass_at = 0

    def drain(self, providers, should_stop, activity):
        if not providers or should_stop():
            return 0
        if not self.pending:
            if self.now() < self.next_pass_at:
                return 0
            subjects = {}
            for row in self.metadata.repository.open_conflict_subjects():
                key = (row['entry_id'], row['recording_id'])
                subjects.setdefault(key, set()).add(row['field'])
            # Source grooming can acquire a YouTube year after the recording's
            # provider jobs finished. Reuse this same bounded background pass
            # to compare it, including other tracks on the captured release.
            for row in self.metadata.repository.youtube_year_subjects():
                subjects.setdefault((row['entry_id'], row['recording_id']), set())
            self.pending.extend(subjects.items())
            self.next_pass_at = self.now() + 3600
        if not self.pending:
            return 0
        (entry, recording), fields = self.pending[0]
        try:
            visited = self._groom(entry, recording, fields, providers, should_stop, activity)
        except (WorkBudgetExceeded, WorkClosing):
            raise
        except Exception:
            # The worker logs this failure. Preserve its stored evidence and
            # revisit next pass, while allowing later independent conflicts on.
            self.pending.popleft()
            raise
        if visited:
            self.pending.popleft()
        return visited

    def _groom(self, entry, recording, fields, providers, should_stop, activity):
        track = self.tracks.catalog_subject(entry)
        if track is None or track['recording_id'] != recording:
            return 1
        if not fields:
            if self.state.youtube_year_candidate(entry) is None:
                return 1
            fields = {'mb_year'}
        saved = self.state.enrichment_provider_state(recording, include_previous=True, entry_id=entry)
        before = self.tracks.get_track_enrichment(entry)
        jobs = []
        for provider in providers:
            if provider_queries.deferred_reason(provider, track):
                continue
            prior = saved.get(provider, {})
            if (not prior.get('evidence_available') or prior.get('queued')
                    or prior.get('status') not in ('found', 'no_match')
                    or any(('mb_year' if field == 'year' else field) in fields
                           for field in prior.get('unavailable_fields', ()))):
                jobs.append(provider)
            if prior.get('retry_at', 0) > self.now():
                self.next_pass_at = min(self.next_pass_at, prior['retry_at'])
        try:
            with self.state.subject_guard(entry, recording):
                self.state.queue_provider_jobs(entry, recording, jobs)
            completed = self.run_batch([{**track, 'job_id': recording, 'provider_jobs': jobs}],
                                       'conflicts', should_stop, activity)
        except SubjectChanged:
            completed = set()
        if completed is None or should_stop():
            return 0
        if jobs and not completed:
            for prior in self.state.enrichment_provider_state(recording, include_previous=True).values():
                if prior.get('retry_at', 0) > self.now():
                    self.next_pass_at = min(self.next_pass_at, prior['retry_at'])
        if completed and (jobs or self.tracks.get_track_enrichment(entry) != before):
            self.refresh({track['identity_key']})
        return 1
