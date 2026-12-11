"""Bounded analytics acquisition and independent, guarded publication."""
import json

from yt_playlist.rec import listening_calculations as calculations
from yt_playlist.rec.listening_editions import select
from yt_playlist.rec.listening_insights import candidates


def calculate(analytics, playlists, settings, player_events, now, *, worker_runs=()):
    facts = calculations.ListeningInputs(names=analytics.artist_names(), catalog=analytics.catalog_rows(),
        radio_ids=playlists.radio_playlist_ids(), timezone=settings.get_setting('listening_timezone'),
        mixes=analytics.mix_playlist_ids(), videos=analytics.video_keys(), player=analytics.player(now),
        observations=analytics.observations(now), plays=analytics.plays(now),
        rating_actions=analytics.rating_actions(now), feedback=analytics.feedback(now),
        skips=player_events.skips(0, now), worker_runs=worker_runs)
    return calculations.calculate(facts, now)


class ListeningPreparation:
    def __init__(self, *, snapshot, prepare, publish, discard=None, worker_runs=lambda: (),
                 capture_destination=None, destination_valid=None):
        self.snapshot, self.prepare, self.publish = snapshot, prepare, publish
        self.discard = discard
        self.worker_runs = worker_runs
        self.capture_destination = capture_destination
        self.destination_valid = destination_valid

    def build(self, now):
        with self.snapshot() as source:
            destination = self.capture_destination(source) if self.capture_destination is not None else None
            payload = calculate(source.analytics, source.playlists, source.settings, source.player_events, now,
                                worker_runs=self.worker_runs())
            edition = select(payload, now,
                previous=source.analytics.prepared('listening_edition') or {},
                views=source.analytics.impressions(), pool=candidates(payload))
            edition = {**edition, 'feedback': calculations.feedback_chart(payload)}
            edition['available'] = edition['available'] or edition['feedback']['available']
            chunks, manifest = calculations.partition(payload)
            plan = self.prepare(chunks,
                json.dumps(manifest, separators=(',', ':'), allow_nan=False),
                json.dumps(edition, separators=(',', ':'), allow_nan=False), now,
                input_revision=source.revision)
            published = False
            applied = False
            def commit():
                nonlocal applied
                if self.destination_valid is not None and not self.destination_valid(destination):
                    return False
                self.publish(plan, payload['timezone'])
                applied = True
                return True
            try:
                published = bool(source.publish(commit)) and applied
            finally:
                if not published and self.discard is not None:
                    self.discard(plan)
            if published:
                return payload
        return None
