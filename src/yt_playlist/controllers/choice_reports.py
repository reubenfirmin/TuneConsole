"""Capture report facts, compile detached findings, then publish one coherent projection."""
from yt_playlist.rec import choice_statistics


class ChoiceReports:
    def __init__(self, ledger, *, parameters, album_ids, learners, publish, timezone, calendars,
                 playback_episodes, mix_descriptor, recording_for_source, resolve_recording, choice_recordings,
                 measured_choices):
        self.ledger, self.parameters, self.album_ids = ledger, parameters, album_ids
        self.learners, self.publish = learners, publish
        self.timezone, self.calendars = timezone, calendars
        self.playback_episodes = playback_episodes
        self.mix_descriptor = mix_descriptor
        self.recording_for_source = recording_for_source
        self.resolve_recording = resolve_recording
        self.choice_recordings = choice_recordings
        self.measured_choices = measured_choices

    def compile(self, now, *, refresh=None):
        offers, responses = self.ledger.records('opportunity'), self.ledger.records('response')
        responses = self.measured_choices(responses, now)
        halflife, attribution, horizon, rules = self.parameters()
        aliases = self.album_ids({str(option['id']) for row in offers
            if row['observed_at'] <= now and row['at'] <= now and row['format'] == 'albums'
            for option in row['options']})
        songs = self.choice_recordings({option['recording_id'] for row in offers
            if row['format'] == 'search' and row['observed_at'] <= now and row['at'] <= now
            for option in row['options'] if type(option.get('recording_id')) is int})
        listener_support = {}
        recordings = {}
        for event in responses:
            if event['kind'] != 'save' or not event['id'].startswith('rating:'):
                continue
            details = event.get('details') or {}
            if (recording := details.get('recording_id')) is not None:
                recordings[event['id']] = self.resolve_recording(recording)
            elif video := details.get('video_id'):
                recordings[event['id']] = self.recording_for_source(video)
        report, projection, admitted, eligible = choice_statistics.compile_facts(
            offers, responses, now, halflife=halflife, attribution=attribution, album_ids=aliases,
            timezone=self.timezone(), calendars=self.calendars(), playback_episodes=self.playback_episodes,
            horizon=horizon, search_recordings=songs, rules=rules,
            listener_support=listener_support, mix_descriptor=self.mix_descriptor, heart_recordings=recordings)
        with self.learners() as (commands, head, prepare_views):
            group_bandit = commands.groups(admitted, eligible, now, head) if head else None
            # Visibility has its own publication check and cannot change the preference revision.
            listener_support['visible_offers'] = prepare_views(admitted, eligible, aliases, songs, now)
        if refresh is not None:
            deadlines = [now + 900]
            deadlines.extend(row[field] for row in offers + responses
                for field in ('at', 'observed_at') if row[field] > now)
            if group_bandit and group_bandit.get('expires_at') is not None and group_bandit['expires_at'] > now:
                deadlines.append(group_bandit['expires_at'])
            report['refresh'] = {**refresh, 'next_at': min(deadlines)}
        self.publish(report, projection, now, group_bandit=group_bandit,
                     listener_support=listener_support)
        return report
