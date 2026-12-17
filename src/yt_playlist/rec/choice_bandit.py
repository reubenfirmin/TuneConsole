"""Windowed mix-context response evidence, compiled off the serving path.

This is an allocation heuristic, not an enjoyment model or a causal ranker comparison. A menu
with a known selection supplies relative choice evidence for visible alternatives. Unseen menus
and missing downstream observations supply no failure. Response strengths are explicit hypotheses.
Correlated menus are capped at one unit per musical group and UTC day.
"""
import math

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.library.listen_derive import response_class
from yt_playlist.rec import rec_params

WEIGHTS = ('choice', 'open', 'start', 'completion', 'promotion', 'early_exit')
POLICY = 'theme-raw-genre-response-v2'


def parameters(store):
    return {name: rec_params.get_param(store, 'bandit_reward_' + name) for name in WEIGHTS} | {
        'window_d': rec_params.get_param(store, 'bandit_window_d')}


def _decisions(offers, visible, selections):
    """Keep later deliberate decisions from held menus on their own calendar occasions."""
    for oid, offer in offers.items():
        decisions = selections.get(oid) or [(None, visible.get(oid, set()), offer['at'])]
        for index, (chosen, seen, at) in enumerate(decisions):
            start = offer['at'] if index == 0 else at
            end = decisions[index + 1][2] if index + 1 < len(decisions) else math.inf
            yield oid, offer, chosen, seen, at, start, end


def admitted_decisions(offers, responses, now, excluded, *, params, formats=('mixes',),
                       choice_implies_visible=False):
    """Check clocks and visibility before a controller resolves retained descriptors."""
    since = now - params['window_d'] * 86400
    visible, selections, actions, origins, onsets = {}, {}, {}, {}, {}
    withdrawn = {event['details'].get('action_id') for event in responses
                 if event['kind'] == 'withdraw' and event['observed_at'] <= now and event['at'] <= now}
    for event in sorted(responses, key=lambda e: (e['at'], e['kind'] != 'visible', e['observed_at'], e['id'])):
        check_cancellable_work()
        offer = offers.get(event['opportunity_id'])
        if (not offer or offer['format'] not in formats or not since < offer['at'] <= now
                or offer['observed_at'] > now or event['observed_at'] > now or event['at'] > now
                or event['at'] < offer['at'] or event['id'] in withdrawn or event['kind'] == 'withdraw'):
            continue
        oid = offer['id']
        if event['kind'] == 'visible':
            visible.setdefault(oid, set()).update(event['visible'])
        elif event['kind'] == 'choice':
            if choice_implies_visible:
                # A click establishes exposure to the chosen heading, even when
                # the browser's separate visibility report did not arrive.
                visible.setdefault(oid, set()).add(event['option_id'])
            selections.setdefault(oid, []).append((event['option_id'], set(visible.get(oid, ())), event['at']))
            origins[oid, event['option_id'], event['id']] = event['at']
        if event['option_id'] is not None:
            details = event.get('details') or {}
            key = oid, event['option_id']
            if origin := details.get('choice_action_id'):
                if not isinstance(origin, str) or (*key, origin) not in origins:
                    continue
                decision_at = origins[*key, origin]
            elif details.get('start_at') is not None:
                decision_at = onsets.get((*key, details['start_at']))
                if decision_at is None:
                    continue
            else:
                decision_at = event['at']
            if event['kind'] == 'start' or (event['kind'] == 'experience' and not details.get('kind')):
                onsets[*key, event['at']] = decision_at
            if decision_at != event['at']:
                event = {**event, 'decision_at': decision_at}
            actions.setdefault((oid, event['option_id']), []).append(event)
    for oid, offer, chosen, seen, at, start, end in _decisions(offers, visible, selections):
        if offer['format'] not in formats or not since < offer['at'] <= now:
            continue
        check_cancellable_work()
        if offer.get('context_at', offer['at']) > offer['at']:
            excluded['future_context'] += 1
            continue
        if not seen:
            excluded['unseen'] += 1
            continue
        yield oid, offer, chosen, seen, at, start, end, actions


def observations(decisions, excluded, *, params, expanded_options, rating_advances=frozenset(),
                 rough_composition=False):
    """Detached outcome attribution over admitted decisions and verified descriptors."""
    for oid, offer, chosen, seen, at, start, end, actions in decisions:
        options = expanded_options[oid]
        def signature(option):
            return (option.get('intent'), option.get('label'), option.get('note'),
                    tuple(option['genres']), option.get('group_id'))
        chosen_option = next((option for option in options if str(option['id']) == chosen), None)
        for option in options:
            option_id = str(option['id'])
            if option_id not in seen:
                continue
            if not rough_composition and (not option.get('genres_complete') or not option['genres']):
                excluded['missing_context'] += 1
                continue
            events = [event for event in actions.get((oid, option_id), [])
                      if start <= event.get('decision_at', event['at']) < end]
            kinds = {event['kind'] for event in events}
            completion = early = False
            for event in events:
                details = event.get('details') or {}
                if event['kind'] != 'experience' or details.get('kind') not in {'track_exit', 'ended', 'bye'}:
                    continue
                classification = response_class(details)
                completion |= classification == 'completion'
                early |= (classification == 'skip' and details['kind'] == 'track_exit'
                          and details.get('player_event_id') not in rating_advances)
            selected = chosen == option_id and chosen in seen
            positive = ((params['choice'] if selected else 0)
                        + params['open'] * ('open' in kinds)
                        + params['start'] * ('start' in kinds)
                        + params['completion'] * completion
                        + params['promotion'] * ('promote' in kinds))
            same_area = chosen_option is not None and signature(chosen_option) == signature(option)
            negative = params['choice'] * (chosen in seen and not selected and not same_area) + params['early_exit'] * early
            yield {'opportunity': oid, 'option': option, 'context': {'at': offer['at']},
                   'context_id': signature(option), 'positive': positive, 'negative': negative,
                   'selected': selected,
                   'day': int(at // 86400), 'offer_at': offer['at'],
                   'expires_at': offer['at'] + params['window_d'] * 86400}
