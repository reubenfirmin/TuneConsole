"""Listening interpretations composed from raw persisted player events."""
import json

from yt_playlist.library.listen_derive import (
    ExitRules, SKIP_HISTORY_DAYS, classify_exit, skip_blackouts, skip_events,
)


class PlayerEvents:
    def __init__(self, repository, *, rules=ExitRules, responses=None):
        self.repository = repository
        self.exit_rules = rules
        self.responses = responses

    def _measure(self, rows, rules, until=None):
        if not rows or self.responses is None:
            return rows
        start = min(row['at'] for row in rows)
        end = max(row['at'] for row in rows) if until is None else until
        index = self.responses(start, end, rules)
        return [dict(row, response=index[row['id']]['response']) if row['id'] in index else row
                for row in rows]

    def measured_exits(self, rows, until):
        rules = self.exit_rules()
        advances = self.rating_advance_exit_ids({row['id'] for row in rows})
        return [dict(row, response=row.get('response') or classify_exit(row['position'], row['duration'], rules))
                for row in self._measure(rows, rules, until)
                if row['id'] not in advances and not row.get('rating_advance')]

    def measured_choices(self, responses, now):
        """Annotate detached copies only. The original receipts remain replayable."""
        rules = self.exit_rules()
        endings = [row for row in responses if row['kind'] == 'experience'
                   and row['at'] <= now and row['observed_at'] <= now
                   and (row.get('details') or {}).get('kind') in ('ended', 'track_exit', 'bye')]
        if not endings:
            return responses
        ids = {row['details']['player_event_id'] for row in endings if row['details'].get('player_event_id')}
        index = self.responses(min(row['at'] for row in endings), now, rules) if ids and self.responses else {}
        advances = self.rating_advance_exit_ids(ids)
        updates = {}
        for row in endings:
            details = row['details']
            event = details.get('player_event_id')
            if event in advances:
                response = 'rating_advance'
            elif event in index:
                response = index[event]['response']
            else:
                response = classify_exit(details.get('position'), details.get('duration'), rules)
            updates[row['id']] = dict(row, details=dict(details, response=response,
                response_id=index.get(event, {}).get('event_id') or event or row['id']))
        return [updates.get(row['id'], row) for row in responses]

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
        rules = self.exit_rules()
        for row in self._measure(self.repository.library_exits(since_ts), rules):
            result = row.get('response') or classify_exit(row['position'], row['duration'], rules)
            if row['key'] is not None and result == 'skip':
                latest.setdefault(row['key'], float(row['at']))
        return sorted(latest.items(), key=lambda item: item[1], reverse=True)

    def skips(self, since, until):
        rules = self.exit_rules()
        rows = self.repository.recording_skip_candidates(since, until)
        return list(skip_events(self._measure(rows, rules, until), rules))

    def skip_blackouts(self, now, *, keys=None):
        keys = list(dict.fromkeys(keys)) if keys is not None else None
        if keys == []:
            return {}
        rules = self.exit_rules()
        rows = self.repository.recording_skip_candidates(now - SKIP_HISTORY_DAYS * 86400, now, keys=keys)
        return skip_blackouts(self._measure(rows, rules, now), now, rules)
