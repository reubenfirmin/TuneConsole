"""Resolve onboarding evidence criteria before reading catalog facts."""
from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_ESTIMATE, POOLED_SOURCES

FAMILIAR_SONGS = 2
FAMILIAR_PLAYS = 2
MEASURED_VIBE_SOURCES = ('audio_measurement',)
PROXY_VIBE_SOURCES = (*POOLED_SOURCES, ACOUSTICBRAINZ_ESTIMATE)
VIBE_MINIMUM_SUPPORT = 0
COMPLETED_LASTFM_STATUSES = ('found', 'no_match')


class Readiness:
    def __init__(self, repository, eligibility):
        self.repository, self.eligibility = repository, eligibility

    def familiar_albums(self):
        return self.repository.familiar_albums(
            minimum_songs=FAMILIAR_SONGS, minimum_plays=FAMILIAR_PLAYS)

    def library_sample(self, per_genre):
        return self.repository.library_sample(per_genre, maximum_duration=self.eligibility.maximum_duration())

    def playable_owned(self, *, exclude_generated=False):
        return self.repository.playable_owned(
            exclude_generated=exclude_generated, maximum_duration=self.eligibility.maximum_duration())

    def playable_local(self):
        return self.repository.playable_local(maximum_duration=self.eligibility.maximum_duration())

    def has_vibe_evidence(self):
        return self.repository.has_vibe_evidence(
            sources=MEASURED_VIBE_SOURCES + PROXY_VIBE_SOURCES,
            minimum_support=VIBE_MINIMUM_SUPPORT)

    def vibe_evidence(self):
        return self.repository.vibe_evidence(
            measured_sources=MEASURED_VIBE_SOURCES,
            proxy_sources=PROXY_VIBE_SOURCES, minimum_support=VIBE_MINIMUM_SUPPORT)

    def journey_history(self):
        return self.repository.journey_history(provider='lastfm', completed_statuses=COMPLETED_LASTFM_STATUSES)

    def first_live_at(self):
        return self.repository.first_live_at()

    def has_takeout_listening(self):
        return self.repository.has_takeout_listening()

    def arrival(self):
        return self.repository.arrival()

    def live_starter_played(self, videos):
        return self.repository.live_starter_played(videos)

    def coverage(self):
        return self.repository.coverage()
