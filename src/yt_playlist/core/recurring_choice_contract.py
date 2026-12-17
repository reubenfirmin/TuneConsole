"""Durable format of the current recurring NOW fit."""
from datetime import date
import math

SURFACE = 'recurring_now'
DECISIONS = ('mix_card', 'radio_seed', 'radio_switch', 'home_vibe')
CONTEXT_POLICY = {'hour': 4, 'hour_wide': 6, 'session_stage': 3, 'visible_vibes': 1,
                  'session_length': [600], 'session_length_detailed': [300, 1200], 'listening_gap': [1800, 14400]}
DIMENSIONS = ('hour', 'day_type', 'hour_day_type', 'session_stage', 'session_length',
              'previous_genre', 'listening_gap', 'source_genre', 'hour_wide', 'session_length_detailed')
MAX_DIRECTIONS = 16
MAX_CONTEXTS = 16
MAX_GROUP_FACETS = 512


def validate(value):
    fields = {'at', 'expires_at', 'watermark', 'generation', 'audio_version',
              'taxonomy_version', 'timezone', 'context_policy', 'decisions', 'mix_facets',
              'listening', 'listening_inputs', 'live_checks', 'vibe_selections'}
    if isinstance(value, dict) and 'retention_days' in value:
        fields.update(('retention_days', 'half_life'))
        if any(type(value.get(name)) is not int or value[name] <= 0 for name in ('retention_days', 'half_life')):
            raise ValueError('Invalid recurring NOW retention')
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError('Invalid recurring NOW publication')
    times = value['at'], value['expires_at']
    if (any(type(t) not in (int, float) or not math.isfinite(t) for t in times)
            or times[1] <= times[0]):
        raise ValueError('Invalid recurring NOW lifetime')
    if any(not _token(value[key]) for key in ('watermark', 'audio_version', 'taxonomy_version', 'timezone')):
        raise ValueError('Invalid recurring NOW source')
    if value['generation'] is not None and (type(value['generation']) not in (int, str)
                                             or not value['generation']):
        raise ValueError('Invalid recurring NOW group publication')
    if value['context_policy'] != CONTEXT_POLICY:
        raise ValueError('Invalid recurring NOW context policy')
    decisions = value['decisions']
    if not isinstance(decisions, dict) or set(decisions) - set(DECISIONS):
        raise ValueError('Invalid recurring NOW decision types')
    for report in decisions.values():
        _report(report, {'choices'})
    _report(value['listening'], {'direct', 'generated'}, listening=True)
    inputs = value['listening_inputs']
    if not isinstance(inputs, list) or len(inputs) != 9 or any(type(i) is not int or i < 0 for i in inputs):
        raise ValueError('Invalid recurring NOW listening source')
    vibe = value['vibe_selections']
    if (not isinstance(vibe, dict) or set(vibe) != {'choices', 'days', 'developing'}
            or any(type(vibe[key]) is not int or vibe[key] < 0 for key in ('choices', 'days'))
            or vibe['days'] > vibe['choices'] or not isinstance(vibe['developing'], list)
            or len(vibe['developing']) > MAX_CONTEXTS):
        raise ValueError('Invalid Home Vibe selection report')
    for item in vibe['developing']:
        if (not isinstance(item, dict) or _pattern_fields(item) != {'preset', 'situation', 'choices', 'days'}
                or not _token(item['preset']) or not _token(item['situation'])
                or item['situation'].partition('=')[0] not in DIMENSIONS
                or any(type(item[key]) is not int or not 2 <= item[key] <= vibe[key]
                       for key in ('choices', 'days'))):
            raise ValueError('Invalid developing Home Vibe selection')
    checks = value['live_checks']
    if not isinstance(checks, dict) or set(checks) != set(DECISIONS):
        raise ValueError('Invalid recurring NOW live checks')
    for decision, check in checks.items():
        ranks = (check.get('ordinary_rank'), check.get('pattern_rank')) if isinstance(check, dict) else ()
        offered = check.get('offered_options') if isinstance(check, dict) else None
        if (not isinstance(check, dict)
                or set(check) - {'comparisons'} != {'choices', 'days', 'ordinary_rank', 'pattern_rank', 'offered_options'}
                or any(type(check[key]) is not int or check[key] < 0 for key in ('choices', 'days'))
                or check['days'] > check['choices']
                or (any(rank is not None for rank in (*ranks, offered)) if check['choices'] == 0 else
                    type(offered) not in (int, float) or not math.isfinite(offered) or offered < 2
                    or any(type(rank) not in (int, float) or not math.isfinite(rank)
                           or not 1 <= rank <= offered for rank in ranks))):
            raise ValueError('Invalid recurring NOW live check')
        if 'comparisons' in check:
            pairs = check['comparisons']
            if decision != 'mix_card' or not isinstance(pairs, list) or len(pairs) > check['choices']:
                raise ValueError('Invalid Mix Tape comparisons')
            for pair in pairs:
                _validate_comparison(pair)
    facets = value['mix_facets']
    if not isinstance(facets, dict) or len(facets) > MAX_GROUP_FACETS or any(
            not _token(group) or not isinstance(cues, dict) or len(cues) > 2 * MAX_DIRECTIONS * MAX_CONTEXTS
            or any(not _token(cue) or not _bounded(weight, 0, 1) for cue, weight in cues.items())
            for group, cues in facets.items()):
        raise ValueError('Invalid recurring NOW group facets')
    return value


def _pattern_fields(estimate):
    # Earlier reports retain their counts until the worker refreshes them.
    if 'evidence_dates' in estimate:
        dates = estimate['evidence_dates']
        if (not isinstance(dates, list) or len(dates) != estimate.get('days')
                or not all(_token(day) and date.fromisoformat(day).isoformat() == day for day in dates)
                or dates != sorted(set(dates))):
            raise ValueError('Invalid listening pattern dates')
    return set(estimate) - {'evidence_dates'}


def _validate_comparison(pair):
    positions = pair.get('positions') if isinstance(pair, dict) else None
    if (not isinstance(positions, dict) or len(positions) < 2
            or set(pair) != {'day', 'offer_id', 'selected', 'positions', 'source', 'context',
                             'publication_id', 'ordinary_rank', 'pattern_rank'}
            or not all(_token(pair[key]) for key in ('day', 'offer_id', 'selected', 'context'))
            or pair['source'] not in ('mix_card', 'home_vibe', 'listening')
            or type(pair['publication_id']) is not int or pair['selected'] not in positions
            or any(not _token(key) or type(p) is not int or p < 1 for key, p in positions.items())
            or len(set(positions.values())) != len(positions)
            or any(not _bounded(pair[key], 1, len(positions)) for key in ('ordinary_rank', 'pattern_rank'))):
        raise ValueError('Invalid listening pattern comparison')


def _report(report, counts, *, listening=False):
    support = counts | {'days'}
    if (not isinstance(report, dict) or set(report) not in (support | {'contexts'},
                                                           support | {'contexts', 'candidates'})
            or any(type(report[key]) is not int or report[key] < 0 for key in support)
            or not isinstance(report['contexts'], dict) or len(report['contexts']) > MAX_CONTEXTS):
        raise ValueError('Invalid recurring NOW support')
    candidates = report.get('candidates', {})
    if not isinstance(candidates, dict) or candidates.keys() & report['contexts'].keys():
        raise ValueError('Invalid recurring NOW candidates')
    for key, estimate in candidates.items():
        fields = support | {'episodes', 'effects', 'aliases'} | ({'direct_days'} if listening else {'started'})
        if (not _token(key) or key.partition('=')[0] not in DIMENSIONS
                or not isinstance(estimate, dict) or _pattern_fields(estimate) != fields
                or any(type(estimate[name]) is not int or not 0 <= estimate[name] <= report[name]
                       for name in support)
                or type(estimate['episodes']) is not int or estimate['episodes'] < 2
                or estimate['days'] < 2
                or not isinstance(estimate['effects'], dict)
                or not 0 < len(estimate['effects']) <= MAX_DIRECTIONS
                or any(not _token(cue) or not _bounded(effect, -2, 2)
                       for cue, effect in estimate['effects'].items())
                or not isinstance(estimate['aliases'], dict)
                or estimate['aliases'].keys() - estimate['effects'].keys()
                or any(not isinstance(members, list) or not members
                       or any(not _token(cue) for cue in members)
                       for members in estimate['aliases'].values())
                or (listening and (type(estimate['direct_days']) is not int
                                   or not 0 <= estimate['direct_days'] <= min(estimate['days'], estimate['direct'])))
                or (not listening and (type(estimate['started']) is not int
                                       or not 0 <= estimate['started'] <= estimate['choices']))):
            raise ValueError('Invalid recurring NOW candidate')
    for key, estimate in report['contexts'].items():
        if not _token(key) or key.partition('=')[0] not in DIMENSIONS:
            raise ValueError('Unknown recurring NOW context')
        fields = support | {'effects', 'shares', 'aliases', 'gain'}
        if listening:
            fields.update({'direct_days', 'validation_days'})
        if not isinstance(estimate, dict) or _pattern_fields(estimate) != fields:
            raise ValueError('Invalid recurring NOW estimate')
        effects, shares, aliases = estimate['effects'], estimate['shares'], estimate['aliases']
        if (not isinstance(effects, dict) or not isinstance(shares, dict)
                or not 0 < len(effects) <= MAX_DIRECTIONS or effects.keys() != shares.keys()
                or any(not _token(direction) for direction in effects)
                or any(not _bounded(weight, -1, 1) for weight in effects.values())
                or any(not _bounded(weight, 0, 1) for weight in shares.values())
                or not math.isclose(sum(shares.values()), 1.)
                or any(type(estimate[name]) is not int or not 0 <= estimate[name] <= report[name] for name in support)
                or not 0 < estimate['days'] <= sum(estimate[name] for name in counts)
                or (listening and (type(estimate['direct_days']) is not int
                                   or not 0 <= estimate['direct_days'] <= min(estimate['days'], estimate['direct'])
                                   or type(estimate['validation_days']) is not int
                                   or not 2 <= estimate['validation_days'] <= estimate['direct_days']))
                or not _bounded(estimate['gain'], 0, 1)):
            raise ValueError('Invalid recurring NOW direction weights')
        if (not isinstance(aliases, dict) or aliases.keys() - effects.keys()
                or any(not isinstance(members, list) or not members
                       or any(not _token(cue) or cue in effects for cue in members) for members in aliases.values())):
            raise ValueError('Invalid recurring NOW equivalent cues')
        combined = [cue for members in aliases.values() for cue in members]
        if len(combined) != len(set(combined)):
            raise ValueError('Recurring NOW cue belongs to multiple directions')


def _token(value):
    return isinstance(value, str) and 0 < len(value) <= 256


def _bounded(value, lower, upper):
    return type(value) in (float, int) and lower <= value <= upper
