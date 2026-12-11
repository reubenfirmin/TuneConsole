"""Listening interpretations composed from raw persisted player events."""
import json

from yt_playlist.library.listen_derive import (
    BOUNCE_MAX_S, SKIP_HISTORY_DAYS, SKIP_MAX_S, SKIP_RATIO, classify_exit, skip_blackouts, skip_events,
)


class PlayerEvents:
    def __init__(self, repository):
        self.repository = repository

    def record_sound_feedback(self, keys, source, direction, at, account, started_at):
        self.repository.record_sound_feedback(keys, source, direction, at, account, started_at)

    def record_recommendation_vote(self, axis, source, direction, at, account, started_at, playlist=None):
        self.repository.record_recommendation_vote(axis, source, direction, at, account, started_at, playlist)

    def recommendation_feedback(self, start, end, *, playlist=None):
        return self.repository.recommendation_feedback(start, end, playlist=playlist)

    def recommendation_feedback_revision(self, through=float('inf')):
        return self.repository.recommendation_feedback_revision(through)

    def next_recommendation_feedback(self, after):
        return self.repository.next_recommendation_feedback(after)

    def record_steering(self, axis, source, direction, at, session, *, context=None):
        account = session.account if session else None
        return self.repository.record_steering(axis, source, direction, at, account,
                                               session.started_at if account is not None else None,
                                               context=context)

    def steering_observations(self, start, end):
        return self.repository.steering_observations(start, end)

    def steering_revision(self, through=float('inf')):
        return self.repository.steering_revision(through)

    def next_steering_observation(self, after):
        return self.repository.next_steering_observation(after)

    def record_player_event(self, account_id, kind, video_id, position, duration,
                            playlist_ytm_id, payload, at, *, capture_id=None):
        if capture_id is not None:
            payload = json.dumps({**json.loads(payload or '{}'), 'capture_id': capture_id})
            return self.repository.record_player_event(
                account_id, kind, video_id, position, duration, playlist_ytm_id, payload, at,
                capture_id=capture_id)
        return self.repository.record_player_event(
            account_id, kind, video_id, position, duration, playlist_ytm_id, payload, at)

    def player_events_since(self, since_ts, kind=None):
        return self.repository.player_events_since(since_ts, kind)

    def event_for_capture(self, account_id, at, capture_id):
        return self.repository.event_for_capture(account_id, at, capture_id)

    def playback_activity(self, since, until):
        return self.repository.playback_activity(since, until)

    def completion_events(self, since, until):
        return self.repository.completion_events(since, until)

    def latest_id(self):
        return self.repository.latest_id()

    def activity_added_before(self, after_id, through):
        return self.repository.activity_added_before(after_id, through)

    def completion_evidence_added(self, after_id, through, now):
        return self.repository.completion_evidence_added(after_id, through, now)

    def listening_exits(self, since_ts):
        return self.repository.listening_exits(since_ts)

    def rating_advance_exit_ids(self, event_ids):
        return self.repository.rating_advance_exit_ids(event_ids)

    def recent_skips_with_ts(self, since_ts):
        latest = {}
        for row in self.repository.library_exits(since_ts):
            if row['key'] is not None and classify_exit(row['position'], row['duration']) == 'skip':
                latest.setdefault(row['key'], float(row['at']))
        return sorted(latest.items(), key=lambda item: item[1], reverse=True)

    def skips(self, since, until):
        rows = self.repository.recording_skip_candidates(since, until,
            minimum_position=BOUNCE_MAX_S, maximum_position=SKIP_MAX_S, maximum_ratio=SKIP_RATIO)
        return list(skip_events(rows))

    def skip_blackouts(self, now, *, keys=None):
        keys = list(dict.fromkeys(keys)) if keys is not None else None
        if keys == []:
            return {}
        rows = self.repository.recording_skip_candidates(now - SKIP_HISTORY_DAYS * 86400, now,
            minimum_position=BOUNCE_MAX_S, maximum_position=SKIP_MAX_S, maximum_ratio=SKIP_RATIO, keys=keys)
        return skip_blackouts(rows, now)
