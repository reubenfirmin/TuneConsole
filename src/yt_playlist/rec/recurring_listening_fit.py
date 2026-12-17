"""Estimate which recording attributes recur in comparable listening contexts."""
from collections import defaultdict
from dataclasses import dataclass

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.recurring_choice_contract import DIMENSIONS, MAX_CONTEXTS, MAX_DIRECTIONS
from yt_playlist.library.listening_evidence import GENERATED_COMPLETION_WEIGHT
from yt_playlist.rec.recurring_choice_fit import DAY, MIN_TRAIN_DAYS, date_splits, pattern_dates


@dataclass(frozen=True)
class Play:
    day: str
    at: float
    available_at: float
    episode: tuple
    contexts: dict
    cues: dict
    weight: float


def _support(rows):
    return {'direct': sum(row.weight == 1. for row in rows),
            'generated': sum(row.weight == GENERATED_COMPLETION_WEIGHT for row in rows)}


def _axis(cue):
    if cue.startswith('vibe:'):
        return cue
    return 'genre-intensity' if '/' in cue else cue.partition(':')[0]


def _directions(rows):
    days = defaultdict(set)
    known = [({_axis(cue) for cue in row.cues}, row.cues) for row in rows]
    for row in rows:
        for cue, value in row.cues.items():
            if value > 0:
                days[cue].add(row.day)
    supported = sorted((cue for cue in days if len(days[cue]) >= MIN_TRAIN_DAYS),
                       key=lambda cue: (-len(days[cue]), not cue.startswith('genre:'), cue))
    equivalent = {}
    for cue in supported:
        check_cancellable_work()
        axis = _axis(cue)
        signature = tuple(cues.get(cue, 0.) if axis in axes else None for axes, cues in known)
        equivalent.setdefault(signature, []).append(cue)
    return list(equivalent.values())[:MAX_DIRECTIONS]


def _values(row, directions):
    known = {_axis(cue) for cue in row.cues}
    for cue, *aliases in directions:
        members = (cue, *aliases)
        if all(_axis(key) in known for key in members):
            yield cue, min(row.cues.get(key, 0.) for key in members)


def _means(rows, directions, now, half_life, *, prior=None):
    # Keep one day of repeated listening from overwhelming independent days.
    counts = defaultdict(int)
    for row in rows:
        counts[row.day] += 1
    mass, exposure = defaultdict(float), defaultdict(float)
    for row in rows:
        strength = row.weight * 2 ** ((row.at - now) / (half_life * DAY)) / counts[row.day]
        for cue, value in _values(row, directions):
            mass[cue] += strength * value
            exposure[cue] += strength
    if prior is None:
        return {cue: mass[cue] / known for cue, known in exposure.items() if known}
    # Shrink each measured attribute toward time-agnostic listening. The prior
    # has the weight of the minimum number of independent training dates.
    return {cue: (mass[cue] + MIN_TRAIN_DAYS * baseline) / (exposure[cue] + MIN_TRAIN_DAYS)
            for cue, baseline in prior.items()}


def _gain(rows, directions, baseline, name, buckets):
    daily = defaultdict(list)
    for row in rows:
        expected = buckets.get(row.contexts.get(name))
        values = list(_values(row, directions))
        if values:
            delta = sum((value - baseline[cue]) ** 2 - (value - (expected or baseline)[cue]) ** 2
                        for cue, value in values)
            daily[row.day].append(row.weight * delta / len(values))
    return sum(sum(values) / len(values) for values in daily.values()) / len(daily) if daily else 0.


def _contexts(rows, name):
    result = defaultdict(list)
    for row in rows:
        if (value := row.contexts.get(name)) is not None:
            result[value].append(row)
    return result


def _candidates(rows, now, half_life):
    """Keep descriptive context contrasts separate from predictive corrections."""
    directions = _directions(rows)
    if not directions:
        return {}
    baseline = _means(rows, directions, now, half_life)
    aliases = {cue: members for cue, *members in directions if members}
    result = {}
    for name in DIMENSIONS:
        for value, matching in _contexts(rows, name).items():
            check_cancellable_work()
            days = {row.day for row in matching}
            other_episodes = {row.episode for row in rows if row.contexts.get(name) != value}
            if len(days) < 2 or len({row.episode for row in matching}) < 2 or len(other_episodes) < 2:
                continue
            measured = {cue for row in matching for cue, _ in _values(row, directions)}
            estimate = _means(matching, directions, now, half_life, prior=baseline)
            effects = {cue: estimate[cue] - baseline[cue] for cue in measured
                       if cue in baseline and abs(estimate[cue] - baseline[cue]) > .01}
            if not effects:
                continue
            result[f'{name}={value}'] = {**_support(matching), **pattern_dates(matching),
                'episodes': len({row.episode for row in matching}),
                'direct_days': len({row.day for row in matching if row.weight == 1.}),
                'effects': effects, 'aliases': {cue: aliases[cue] for cue in effects if cue in aliases}}
    return result


def fit(plays, *, now, half_life):
    report = {**_support(plays), 'days': len({row.day for row in plays}), 'contexts': {}}
    rows = [row for row in plays if row.cues]
    if candidates := _candidates(rows, now, half_life):
        report['candidates'] = candidates
    splits = date_splits(rows)
    if splits is None:
        return report
    training, selection, holdout, selection_start = splits
    directions = _directions(training)
    if not directions:
        return report
    # Generated completions contribute to the estimate. Check predictions on
    # later direct plays so repeating the app's own queue cannot confirm it.
    selection = [row for row in selection if row.weight == 1.]
    holdout = [row for row in holdout if row.weight == 1.]
    baseline = _means(training, directions, selection_start, half_life)
    tested = []
    for name in DIMENSIONS:
        check_cancellable_work()
        buckets = {
            value: _means(bucket, directions, selection_start, half_life, prior=baseline)
            for value, bucket in _contexts(training, name).items()
            if len(bucket) < len(training) and len({row.day for row in bucket}) >= MIN_TRAIN_DAYS
            and len({row.episode for row in bucket}) >= MIN_TRAIN_DAYS
        }
        if buckets and (gain := _gain(selection, directions, baseline, name, buckets)) > 0:
            tested.append((gain, name, buckets))
    if not tested:
        return report
    _, name, buckets = max(tested, key=lambda entry: entry[0])
    recent_baseline = _means(rows, directions, now, half_life)
    recent = _contexts(rows, name)
    later = _contexts(holdout, name)
    supported = []
    for value, expected in buckets.items():
        examples = later.get(value, ())
        if len({row.day for row in examples}) < 2 or len({row.episode for row in examples}) < 2:
            continue
        gain = _gain(examples, directions, baseline, name, {value: expected})
        if gain > 0:
            supported.append((gain, value))
    aliases = {cue: members for cue, *members in directions if members}
    for gain, value in sorted(supported, reverse=True)[:MAX_CONTEXTS]:
        matching = recent[value]
        expected = _means(matching, directions, now, half_life, prior=recent_baseline)
        total = sum(expected.values())
        report['contexts'][f'{name}={value}'] = {**_support(matching), **pattern_dates(matching), 'gain': min(1., gain),
            'direct_days': len({row.day for row in matching if row.weight == 1.}),
            'validation_days': len({row.day for row in later[value]}),
            'effects': {cue: weight - recent_baseline[cue] for cue, weight in expected.items()},
            'shares': {cue: weight / total for cue, weight in expected.items()}, 'aliases': aliases}
    for key in report['contexts']:
        report.get('candidates', {}).pop(key, None)
    return report
