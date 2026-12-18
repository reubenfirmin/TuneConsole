"""Recommendation event meaning, editorial rotation and reports."""

from yt_playlist.core import mix_choice_policy
from yt_playlist.repos import served_facts
from yt_playlist.core.evidence_ledger import library_byte_budget
from yt_playlist.core.worker_coordinator import finalize, finalizer
from yt_playlist.rec.scorecard_attribution import Attribution
from yt_playlist.repos import recommendation_impressions

RESPONSE_RETAIN_DAYS = 90
RETENTION_BATCH_SIZE = 256


class RecommendationLedger:
    def __init__(self, repository, guard, *, ledger_factory, playback, impressions, measured_exits=None):
        self.measured_exits = measured_exits
        self.repository, self.guard = repository, guard
        self.ledger_factory = ledger_factory
        self.playback = playback
        self.impressions = impressions

    def scorecard_inputs(self, start, end, outcome_window_h=24,
                         impression_id=None, experiments_only=False):
        repository = self.repository
        impressions = repository.scorecard_impressions(
            start, end, impression_id=impression_id, experiments_only=experiments_only)
        for row in impressions:
            row['provenance'] = served_facts.reporting_trace(row.pop('facts'))
        keys = {row['identity_key'] for row in impressions}
        horizon = max(0., float(outcome_window_h)) * 3600.
        if not keys:
            return impressions, Attribution([], [], [], [], [], horizon)
        facts = repository.scorecard_facts()
        owners = facts.owners(keys, start - horizon, end + horizon, policy_kind='live')
        plays, responses = facts.outcomes(keys, start, end + horizon)
        exits = facts.exits(start, end + horizon, kinds=('track_exit', 'bye', 'ended'))
        if self.measured_exits is not None:
            exits = self.measured_exits(exits, end + horizon)
        videos = facts.video_owners({row['video_id'] for row in exits if row['video_id']},
                                   start - horizon, end + horizon, policy_kind='live')
        attribution = Attribution(owners, videos, plays, responses, exits, horizon)
        missing = attribution.missing_videos()
        # Earlier live snapshots retain ownership after later catalog edits.
        # Legacy reports without snapshots use owned entries before discovery.
        for discovered in (False, True):
            unresolved = missing - attribution.fallback.keys()
            if unresolved:
                attribution.add_fallback(facts.catalog_keys(unresolved, discovered=discovered))
        return impressions, attribution

    def served_recommendation_inputs(self, impression_id):
        result = self.impressions.facts(impression_id)
        if result is None:
            return None
        inputs = (None if result['provenance'].get('policy_kind') == 'counterfactual' else
                  self.scorecard_inputs(result['served_at'], result['served_at'] + 1,
                                        impression_id=impression_id))
        return result, inputs

    def experiment_inputs(self, start, end, mature_end):
        inputs = self.scorecard_inputs(start, mature_end, experiments_only=True)
        return inputs, self.repository.experiment_shadows(start, end)

    def publish_mix_menu(self, record, context):
        plan = mix_choice_policy.menu_plan(record, context)
        finalize(self.repository.publish_mix_menu, plan)
        return self._mix_projection(record)

    def expand_mix_options(self, options):
        return [({**self.repository.mix_descriptor(option['descriptor_id']), **option}
                 if 'descriptor_id' in option else mix_choice_policy.visible_option(option))
                for option in options]

    def mix_descriptor(self, descriptor_id):
        return self.repository.mix_descriptor(descriptor_id)

    def album_playback_context(self):
        return self.playback.album()

    def remember_album_playback_context(self, value):
        return self.playback.remember_album(value)

    def bind_album_playback_context(self, pending, account_id):
        return self.playback.bind_album(pending, account_id)

    def has_served_request(self, request_id):
        return self.repository.has_served_request(request_id)

    def bind_choice_playback(self, account_id, playlist, video, opportunity, option, now, window_s, *, response_id=None):
        return self.playback.bind_choice(account_id, playlist, video, opportunity, option, now, window_s,
                                         response_id=response_id)

    def choice_playback(self, account_id, playlist, video, now, window_s):
        binding = self.playback.choice(account_id, playlist, video, now, window_s)
        if binding is not None and (response_id := binding.pop('response_id', None)) is not None:
            response = self.evidence().get('response', response_id)
            if response is None:
                return None
            binding.update(opportunity_id=response['opportunity_id'], option_id=response['option_id'])
            if origin := (response.get('details') or {}).get('choice_action_id'):
                binding['choice_action_id'] = origin
        return binding

    def evidence(self):
        return self.ledger_factory(self._evidence_budget,
                                   opportunity_projection=self._mix_projection)

    def _evidence_budget(self):
        return library_byte_budget(self.repository.library_recording_count())

    def _mix_projection(self, record):
        if not record or 'context' not in record:
            return record
        facts = self.repository.mix_projection_facts(record.get('id'), record['context'],
                                                     mixes=record.get('format') == 'mixes')
        return mix_choice_policy.project(record, facts)

    def record_recommendation_outcomes(self, event_id, kind, keys, now, generated=False, *, prune=True):
        if kind not in {'open', 'start', 'save', 'promotion'}:
            raise ValueError('unsupported recommendation response')
        rows = [(event_id, kind, key, now, int(generated)) for key in set(keys) if key]
        finalize(self.repository.insert_recommendation_outcomes, rows)
        if prune:
            self.maintain_responses(now)

    def maintain_responses(self, now):
        self._prune_response_batch(now - RESPONSE_RETAIN_DAYS * 86400)

    def record_served_impressions(self, request_id, surface, items, now, prune_before=None):
        rows = []
        for item in items:
            key = item.get('identity_key') or item.get('key')
            if not key:
                continue
            provenance = item.get('provenance') or {}
            rows.append((request_id, surface, item.get('lane') or '', item.get('mode_id'), key,
                         int(item['rank']), item.get('score'), provenance, now))
        self.impressions.record(rows)
        if prune_before is not None:
            self._prune_impression_batch(prune_before)
            self._prune_response_batch(prune_before)

    @finalizer
    def _prune_impression_batch(self, before):
        return self.repository._prune_impression_batch(before)

    @finalizer
    def _prune_response_batch(self, before):
        return self.repository._prune_response_batch(before)

    def lane_impression_counts(self, since=None):
        return self.repository.lane_impression_counts(since)

    def maintain_impressions(self, now):
        return self.impressions.maintain(now, before=now - RESPONSE_RETAIN_DAYS * 86400)

    def story_views(self):
        return self.repository.story_views()

    @finalizer
    def record_story_views(self, subjects, now):
        return self.repository.record_story_views(set(subjects), now, surface='into_recently',
                                                  cooldown_s=recommendation_impressions.STORY_VIEW_COOLDOWN_S)

    @finalizer
    def bump_card_view(self, card, now):
        return self.repository.bump_card_view(card, now)

    @finalizer
    def record_home_visit(self, cards, now, *, refreshes=None):
        # Compute overrides against the writer's current counters in this short
        # publication. Home followups otherwise run with a query-only reader.
        overrides = {}
        for card, cap in (refreshes or {}).items():
            cap = max(1, cap)
            current = self.repository.card_views(card)
            overrides[card] = (max(0, current - 1) // cap + 1) * cap + 1
        return self.repository.bump_card_views(cards, now, overrides=overrides)

    def card_views(self, card):
        return self.repository.card_views(card)

    @finalizer
    def refresh_card(self, card, cap, now):
        cap = max(1, cap)
        current = self.repository.card_views(card)
        views = (max(0, current - 1) // cap + 1) * cap + 1
        self.repository.set_card_views(card, views, now)
