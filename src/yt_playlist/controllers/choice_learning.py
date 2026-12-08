"""Verify offer admission before acquiring descriptors for detached learning."""
from yt_playlist.rec import choice_bandit, group_learning


class ChoiceLearning:
    def __init__(self, *, expand, parameters, axes, rating_advances):
        self.expand, self.parameters, self.axes = expand, parameters, axes
        self.rating_advances = rating_advances

    def capture(self, offers, responses, now):
        params = self.parameters()
        excluded = dict.fromkeys(('unseen', 'future_context', 'missing_context',
            'unmapped_definition', 'legacy_ambiguous'), 0)
        decisions = list(choice_bandit.admitted_decisions(offers, responses, now, excluded, params=params,
            formats=('mixes', 'radio'), choice_implies_visible=True))
        admitted = {oid: offer for oid, offer, *_ in decisions}
        expanded = {oid: self.expand(offer['options']) for oid, offer in admitted.items()}
        exit_ids = {event['details']['player_event_id'] for event in responses if event['opportunity_id'] in admitted
                    and event['kind'] == 'experience' and event['details'].get('kind') == 'track_exit'
                    and 'player_event_id' in event['details']}
        observed = list(choice_bandit.observations(decisions, excluded, params=params, expanded_options=expanded,
            rating_advances=self.rating_advances(exit_ids), rough_composition=True))
        return observed, params, excluded

    def groups(self, offers, responses, now, head):
        observed, params, excluded = self.capture(offers, responses, now)
        return group_learning.compile(observed, now, head, params=params, excluded=excluded,
            axes=self.axes(group_learning.genre_labels(observed, head)))
