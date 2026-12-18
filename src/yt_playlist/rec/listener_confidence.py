"""Reliability of a subject estimate from the evidence already selected for it."""
from collections import defaultdict


PARAMETERS = ('confidence_days', 'confidence_conflict')


def reliability(days, freshness, params, *, positive=None):
    """Experiment 21. Agreement is symmetric about an even split."""
    half = params['confidence_days']
    share = positive / days if days and positive is not None else 0.
    agreement = 1 - params['confidence_conflict'] * 4 * share * (1 - share)
    weight = days / (days + half) * agreement
    reasons = []
    if days < half:
        reasons.append('sparse' if days else 'unobserved')
    if 0 < share < 1:
        reasons.append('conflicting')
    if freshness < 1:
        reasons.append('aging')
    detail = dict(independent_days=days, freshness=freshness, reasons=reasons,
                  weight=weight, confidence=weight * freshness)
    if positive is not None:
        detail.update(positive_days=positive, negative_days=days - positive)
    return detail


def assess(events, rates, params, freshness, *, direct=False):
    """A session crossing midnight and several sessions on one date each get one vote.

    The score already includes time decay. Only apply the remaining weight to
    it. Response probabilities start from an unaged count and need both.
    """
    episodes, dates = set(), set()
    positive = 0
    outcomes = defaultdict(list)
    for event in sorted(events, key=lambda e: e['at'], reverse=True):
        day = event.get('day')
        episode = event.get('episode', day)
        if day is None or episode in episodes or day in dates:
            continue
        episodes.add(episode)
        dates.add(day)
        positive += event['direction'] > 0
        for name, value in event.get('values', {}).items():
            if name == 'late':
                start = rates.get(name, {}).get('observed_from')
                if start is None or event['at'] < start:
                    continue
            outcomes[name].append(value)
    details = reliability(len(dates), freshness, params, positive=positive)
    if direct:
        details.update(confidence=1., weight=1., reasons=['explicit'])
    predictions = {}
    for name in ('complete', 'early', 'late', 'pause'):
        if name not in rates:
            continue
        baseline = rates[name]['baseline']
        values = outcomes[name]
        count, hits = len(values), sum(values)
        certainty = reliability(count, freshness, params, positive=hits)['confidence'] if count else 0.
        rate = baseline + certainty * (hits / count - baseline) if count else baseline
        predictions[name] = dict(rate=rate, baseline=baseline, count=count, hits=hits, confidence=certainty)
    return dict(confidence=details['confidence'], reliability=details, response_rates=predictions)
