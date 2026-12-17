"""Verify immutable menu/action custody before publishing listening evidence."""
import hashlib
import math

from yt_playlist.core import mix_choice_policy as mix_choices
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.controllers.choice_context import ChoiceContexts


class ChoiceEvidence:
    def __init__(self, ledger, *, publish_mix):
        self.ledger, self.publish_mix = ledger, publish_mix

    def issue(self, record, context, *, reuse=False):
        identity = record['id']
        if reuse and self.ledger.get('opportunity', identity) is not None:
            return identity
        if record.get('album_pool'):
            # Preparation already published the exact model context and album
            # pool. Retain those identities instead of expanding and copying
            # their contents into a new artifact for every menu.
            context_id = context['artifact']
            if self.ledger.get('artifact', context_id) is None:
                raise ValueError('Prepared listening context is no longer retained')
            expanded = self.ledger.project_opportunity(record)
            prediction = issued_record(expanded, context_id=context_id)
            record = {**prediction, 'options': record['options']}
            self.ledger.put('opportunity', identity, record)
            return identity
        contexts = ChoiceContexts(self.ledger)
        context = (contexts.mix(context) if record['format'] == 'mixes'
                   else mix_choices.context(contexts.manifest(context)))
        record = issued_record(record, context)
        if record['format'] == 'mixes':
            # Descriptor custody is acknowledged before its immutable event file.
            record = self.publish_mix(record, record['context'])
        self.ledger.put('opportunity', identity, record, artifact=context)
        return identity

    def respond(self, opportunity_id, kind, now, *, option_id, action_id, visible, details):
        offer = self.ledger.get('opportunity', opportunity_id)
        if offer is None:
            return False
        record = response_record(offer, kind, now, option_id=option_id, action_id=action_id,
                                 visible=visible, details=details)
        previous = self.ledger.get('response', record['id'])
        if previous:
            if (previous['opportunity_id'], previous['kind'], previous['option_id']) != (
                    opportunity_id, kind, record['option_id']):
                raise ValueError('Response ID was reused for another action')
            return False
        saved = self.ledger.put('response', record['id'], record)
        return saved


def issued_record(record, context=None, *, context_id=None):
    options = record['options']
    scores = [option.get('score') for option in options]
    scored = all(isinstance(score, (int, float)) and math.isfinite(score) for score in scores)
    prediction = [str(options[i]['id']) for i in sorted(range(len(options)),
        key=lambda i: (-scores[i], i))] if scored else None
    return {**record, 'context': context_id or hashlib.sha256(canonical(context)).hexdigest(),
            'prediction': prediction, 'prediction_status': 'issued' if scored else 'unscored'}


def response_record(offer, kind, now, *, option_id, action_id, visible, details):
    ids = {str(option['id']) for option in offer['options']}
    if (option_id is not None and str(option_id) not in ids) or not set(map(str, visible)) <= ids:
        raise ValueError('Response does not belong to this opportunity')
    if now < offer['at']:
        raise ValueError('Response precedes its opportunity')
    if offer['format'] == 'mixes' and details:
        details = {key: value for key, value in details.items()
            if key not in {'tracks', 'keys', 'feature', 'recipe', 'group_id', 'group_version', 'group_generation'}}
    elif details and isinstance(details.get('tracks'), list):
        details = {**details, 'tracks': [
            {k: item[k] for k in ('video_id', 'key') if k in item}
            if isinstance(item, dict) else item for item in details['tracks']]}
    identity = action_id or f"{offer['id']}:{kind}:{option_id or ''}"
    at = now
    if kind == 'choice' and offer['format'] == 'radio' and details and details.get('episode_id'):
        requested = details.get('launch_requested_at')
        if type(requested) in (int, float) and offer['at'] <= requested <= now:
            at = requested
    return {'schema': 1, 'id': identity, 'opportunity_id': offer['id'], 'kind': kind,
        'option_id': str(option_id) if option_id is not None else None,
        'at': at, 'observed_at': now, 'source': 'live', 'precision': 'exact',
        'visible': sorted(map(str, visible)), 'details': details or {}}
