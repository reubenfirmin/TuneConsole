"""Fit contextual changes in deliberate choice among known displayed alternatives."""
from collections import Counter, defaultdict
from dataclasses import dataclass
import math
from statistics import mean

import numpy as np

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.recurring_choice_contract import DECISIONS, DIMENSIONS, MAX_CONTEXTS, MAX_DIRECTIONS
from yt_playlist.rec import choice_attribution
from yt_playlist.rec.recurring_choices import direction_value

DAY = 86400
MAX_CHOICES = 384
MIN_TRAIN_DAYS = 3
BASE_FEATURES = 2  # Display position and the incumbent score.


@dataclass(frozen=True)
class Choice:
    day: str
    at: float
    episode: str
    contexts: dict
    options: tuple
    selected: int
    strength: float
    available_at: float = 0.
    corroborated_at: float | None = None
    baseline: tuple = ()
    projection_id: int | None = None
    projection_context: str | None = None
    projected: tuple = ()
    pattern_source: str | None = None
    offer_id: str | None = None
    option_ids: tuple = ()


def observations(offers, responses, now, *, attribution, since):
    """Use each offer's local day and context, with pre-choice visibility, once per menu."""
    offers = {offer['id']: offer for offer in offers
              if since <= offer['at'] <= now and offer['observed_at'] <= now and offer.get('recurring')}
    responses = [row for row in choice_attribution.observed_responses(responses, now)
                 if not (row.get('details') or {}).get('panel_only')
                 and not (row.get('details') or {}).get('continuation')]
    # Use the shared action matcher so duplicate callbacks on overlapping
    # menus never create additional votes. Automatic starts supply no choice.
    decisions = defaultdict(list)
    for decision in choice_attribution.actions(offers, responses, attribution):
        decisions[decision['offer']['id']].append(decision)
    first_seen = {}
    for row in responses:
        identity = row['opportunity_id']
        if row['kind'] == 'visible' and identity in offers and row['at'] >= offers[identity]['at']:
            for option in row['visible']:
                first_seen.setdefault((identity, option), row['observed_at'])
    result = {decision: [] for decision in DECISIONS}
    for offer in sorted(offers.values(), key=lambda row: (row['at'], row['id']), reverse=True):
        check_cancellable_work()
        captured = offer['recurring']
        if captured['decision'] == 'radio_switch' and not captured.get('source'):
            continue
        rows = result[captured['decision']]
        if len(rows) >= MAX_CHOICES:
            continue
        for decision in decisions[offer['id']]:
            event = decision['choice']
            if event['kind'] != 'choice' or not decision['shown']:
                continue
            # The branch exposure proves which stream headings were shown.
            # An explicit song click has a different comparison set.
            if captured['decision'] == 'radio_switch' and (event.get('details') or {}).get('video_id') is not None:
                continue
            shown = [option for _, option in decision['alternatives'] if not option.get('active')]
            if any(str(option['id']) not in captured['options'] or type(option.get('position')) is not int
                   or option['position'] < 1 for option in shown):
                continue
            if len({option['position'] for option in shown}) != len(shown):
                continue
            options = [(str(option['id']), option['position'], captured['options'][str(option['id'])]['cues'])
                       for option in shown]
            choices = [identity for identity, _, _ in options]
            if len(choices) < 2 or event['option_id'] not in choices:
                continue
            if not any(cues != options[0][2] for _, _, cues in options[1:]):
                continue
            corroborated = min((row['observed_at'] for row in decision['outcomes'] if row['kind'] == 'start'),
                               default=None)
            projection = captured.get('projection') or {}
            if captured['decision'] == 'mix_card' and projection:
                context = projection.get('context')
                if (projection.get('source') not in ('mix_card', 'home_vibe', 'listening')
                        or not any(context == f'{key}={value}' for key, value in captured['contexts'].items())):
                    projection = {}
            scores = [captured['options'][identity] for identity in choices]
            if captured['decision'] == 'radio_switch' and any(
                    score.get('score_offer') != offer['id'] for score in scores):
                scores = []
            choice_episode = (event.get('details') or {}).get('episode_id')
            session = captured.get('session')
            if captured['decision'] == 'radio_seed' and choice_episode:
                session = choice_episode
            rows.append(Choice(captured['day'], event['at'],
                session or choice_episode or offer['episode_id'],
                captured['contexts'], tuple((position, cues) for _, position, cues in options),
                choices.index(event['option_id']), .5,
                max(offer['observed_at'], event['observed_at'],
                    *(first_seen[offer['id'], identity] for identity in choices)), corroborated,
                tuple(score.get('baseline') for score in scores),
                projection_id=projection.get('publication_id'), projection_context=projection.get('context'),
                projected=tuple(score.get('projected') for score in scores),
                pattern_source=projection.get('source') if captured['decision'] == 'mix_card' else None,
                offer_id=offer['id'], option_ids=tuple(choices)))
            break
    return {decision: sorted(rows, key=lambda row: (row.day, row.at)) for decision, rows in result.items()}


def date_splits(rows):
    """Reserve separate dates to select a context and verify its predictions."""
    days = sorted({row.day for row in rows})
    if len(days) < MIN_TRAIN_DAYS + 3:
        return None
    training_end = min(max(MIN_TRAIN_DAYS, len(days) * 3 // 5), len(days) - 3)
    selection_end = min(max(training_end + 1, len(days) * 4 // 5), len(days) - 2)
    selection_start = min(row.at for row in rows if row.day == days[training_end])
    holdout_start = min(row.at for row in rows if row.day == days[selection_end])
    training = [row for row in rows if row.day < days[training_end] and row.available_at < selection_start]
    selection = [row for row in rows if days[training_end] <= row.day < days[selection_end]
                 and row.available_at < holdout_start]
    holdout = [row for row in rows if row.day >= days[selection_end]]
    return training, selection, holdout, selection_start


def live_check(rows):
    """Summarize later choices whose shown options have both offer-time scores."""
    by_day = defaultdict(list)
    comparisons = []
    for row in rows:
        if pair := live_pair(row):
            by_day[row.day].append((*pair, len(row.options)))
            if row.pattern_source and row.offer_id:
                comparisons.append(dict(day=row.day, offer_id=row.offer_id, selected=row.option_ids[row.selected],
                    positions={key: option[0] for key, option in zip(row.option_ids, row.options, strict=True)},
                    source=row.pattern_source, context=row.projection_context, publication_id=row.projection_id,
                    ordinary_rank=pair[0], pattern_rank=pair[1]))
    return {'choices': sum(map(len, by_day.values())), 'days': len(by_day),
            **({'comparisons': comparisons} if comparisons else {}),
            'ordinary_rank': (mean(mean(pair[0] for pair in pairs) for pairs in by_day.values())
                              if by_day else None),
            'pattern_rank': (mean(mean(pair[1] for pair in pairs) for pairs in by_day.values())
                             if by_day else None),
            'offered_options': (mean(mean(pair[2] for pair in pairs) for pairs in by_day.values())
                                if by_day else None)}


def live_pair(row):
    scores = row.baseline + row.projected
    if (not row.projection_context or type(row.projection_id) is not int or len(row.options) < 2
            or len(row.baseline) != len(row.options) or len(row.projected) != len(row.options)
            or not all(type(score) in (int, float) and math.isfinite(score) for score in scores)):
        return None
    return _chosen_rank(row.baseline, row.selected), _chosen_rank(row.projected, row.selected)


def _chosen_rank(scores, selected):
    chosen = scores[selected]
    return 1 + sum(score > chosen for score in scores) + (scores.count(chosen) - 1) / 2


def pattern_dates(rows):
    dates = sorted({row.day for row in rows})
    return {'days': len(dates), 'evidence_dates': dates}


def fit(rows, *, now, half_life):
    """Select a context on later dates and verify it on a separate chronological holdout."""
    report = {'choices': len(rows), 'days': len({row.day for row in rows}), 'contexts': {}}
    if candidates := _candidates(rows, now):
        report['candidates'] = candidates
    splits = date_splits(rows)
    if splits is None:
        return report
    training, selection, holdout, selection_start = splits
    directions = _directions(training)
    if len(directions) < 2:
        return report
    options = max(len(row.options) for row in rows)
    base = _estimate(training, directions, options, selection_start, half_life)
    comparison = _buckets(training, selection)
    tested = []
    for name in DIMENSIONS:
        buckets = _estimate_buckets(comparison.get(name, ()), directions, options, selection_start, half_life, base)
        if buckets:
            gain = _gain(selection, directions, options, name, base, buckets)
            if gain > 0:
                tested.append((gain, name, buckets))
    if not tested:
        return report
    _, name, buckets = max(tested, key=lambda entry: entry[0])
    confirmed = {}
    for value, (parameters, identifiable) in buckets.items():
        later = [row for row in holdout if row.contexts.get(name) == value]
        if len({row.day for row in later}) < 2:
            continue
        gain = _gain(later, directions, options, name, base, {value: (parameters, identifiable)})
        if gain > 0:
            confirmed[value] = gain, identifiable
    if not confirmed:
        return report
    # Refit only the candidate that passed both date splits, using current evidence.
    base = _estimate(rows, directions, options, now, half_life)
    for value, (gain, identifiable) in confirmed.items():
        matching = [row for row in rows if row.contexts.get(name) == value]
        if now - max(row.at for row in matching) >= 4 * half_life * DAY:
            continue
        estimates = _estimate(matching, directions, options, now, half_life, prior=base, identifiable=identifiable)
        logits = estimates[BASE_FEATURES:]
        shares = np.exp(logits - max(logits))
        shares /= shares.sum()
        report['contexts'][f'{name}={value}'] = {
            'effects': dict(zip((cues[0] for cues in directions),
                                np.clip(logits - base[BASE_FEATURES:], -1., 1.).tolist(), strict=True)),
            'shares': dict(zip((cues[0] for cues in directions), shares.tolist(), strict=True)),
            'aliases': {cues[0]: list(cues[1:]) for cues in directions if len(cues) > 1},
            **pattern_dates(matching), 'choices': len(matching), 'gain': min(1., gain),
        }
    for key in report['contexts']:
        report.get('candidates', {}).pop(key, None)
    return report


def _choice_margins(rows, directions, now):
    """Describe chosen sounds relative to visible alternatives, one vote per date."""
    daily = defaultdict(lambda: defaultdict(list))
    for row in rows:
        weight = 1. if row.corroborated_at is not None and row.corroborated_at <= now else row.strength
        for cue, *aliases in directions:
            values = [direction_value(option, (cue, *aliases)) for _, option in row.options]
            daily[row.day][cue].append(weight * (values[row.selected] - sum(values) / len(values)))
    by_cue = defaultdict(list)
    for cues in daily.values():
        for cue, margins in cues.items():
            by_cue[cue].append(sum(margins) / len(margins))
    return {cue: sum(margins) / len(margins) for cue, margins in by_cue.items()}


def _candidates(rows, now):
    directions = _directions(rows)
    if not directions:
        return {}
    baseline = _choice_margins(rows, directions, now)
    aliases = {cue: members for cue, *members in directions if members}
    result = {}
    for name in DIMENSIONS:
        by_value = defaultdict(list)
        for row in rows:
            if (value := row.contexts.get(name)) is not None:
                by_value[value].append(row)
        for value, matching in by_value.items():
            check_cancellable_work()
            days = {row.day for row in matching}
            other_episodes = {row.episode for row in rows if row.contexts.get(name) != value}
            if len(days) < 2 or len({row.episode for row in matching}) < 2 or len(other_episodes) < 2:
                continue
            observed = _choice_margins(matching, directions, now)
            effects = {cue: observed[cue] - baseline[cue] for cue in observed
                       if abs(observed[cue] - baseline[cue]) > .01}
            if effects:
                result[f'{name}={value}'] = {'choices': len(matching), **pattern_dates(matching),
                    'episodes': len({row.episode for row in matching}),
                    'started': sum(row.corroborated_at is not None and row.corroborated_at <= now
                                   for row in matching),
                    'effects': effects, 'aliases': {cue: aliases[cue] for cue in effects if cue in aliases}}
    return result


def _directions(training):
    seen, chosen = defaultdict(set), defaultdict(set)
    for row in training:
        for _, cues in row.options:
            for cue in cues:
                seen[cue].add(row.day)
        for cue in row.options[row.selected][1]:
            chosen[cue].add(row.day)
    supported = sorted((cue for cue, days in seen.items() if len(days) >= MIN_TRAIN_DAYS and len(chosen[cue]) >= 2),
                       key=lambda cue: (-len(chosen[cue]), -len(seen[cue]), not cue.startswith('genre:'), cue))
    equivalent = defaultdict(list)
    for cue in supported:
        # Only differences within a displayed set can affect the choice model.
        signature = tuple(round(cues.get(cue, 0.) - row.options[0][1].get(cue, 0.), 12)
                          for row in training for _, cues in row.options[1:])
        if any(signature):
            equivalent[signature].append(cue)
    return list(equivalent.values())[:MAX_DIRECTIONS]


def _buckets(training, selection):
    result = defaultdict(list)
    for name in DIMENSIONS:
        available = {row.contexts.get(name) for row in selection} - {None}
        by_value = defaultdict(list)
        for row in training:
            if (value := row.contexts.get(name)) in available:
                by_value[value].append(row)
        for value, rows in sorted(by_value.items(), key=lambda item: (-len(item[1]), item[0]))[:MAX_CONTEXTS]:
            if (len({row.day for row in rows}) >= MIN_TRAIN_DAYS
                    and len({row.episode for row in rows}) >= MIN_TRAIN_DAYS and len(rows) < len(training)):
                result[name].append((value, rows))
    return result


def _estimate_buckets(buckets, directions, options, now, half_life, base):
    result = {}
    for value, rows in buckets:
        identifiable = [_order_varies(rows, members) for members in directions]
        if any(identifiable):
            parameters = _estimate(rows, directions, options, now, half_life, prior=base, identifiable=identifiable)
            result[value] = parameters, identifiable
    return result


def _order_varies(rows, members):
    orders = defaultdict(set)
    for row in rows:
        ordered = sorted((direction_value(cues, members), position) for position, cues in row.options)
        (low, low_position), (high, high_position) = ordered[0], ordered[-1]
        if high > low:
            orders[high_position < low_position].add(row.day)
    return len(orders) == 2 and len(set.union(*orders.values())) >= MIN_TRAIN_DAYS


def _design(rows, directions, options):
    design = np.zeros((len(rows), options, BASE_FEATURES + len(directions)))
    shown = np.zeros((len(rows), options), dtype=bool)
    selected = np.asarray([row.selected for row in rows], dtype=int)
    for index, row in enumerate(rows):
        shown[index, :len(row.options)] = True
        incumbent = [0.] * len(row.options)
        if row.baseline and all(type(value) in (float, int) and math.isfinite(value) for value in row.baseline):
            low, high = min(row.baseline), max(row.baseline)
            if high > low:
                incumbent = [(value - low) / (high - low) for value in row.baseline]
        for option, (position, cues) in enumerate(row.options):
            design[index, option] = [1. / math.sqrt(position), incumbent[option],
                                     *(direction_value(cues, members) for members in directions)]
    return design, shown, selected


def _probability(design, shown, parameters):
    logits = np.where(shown, np.einsum('ijk,k->ij', design, parameters), -np.inf)
    mass = np.exp(logits - logits.max(axis=1, keepdims=True))
    return mass / mass.sum(axis=1, keepdims=True)


def _estimate(rows, directions, options, now, half_life, *, prior=None, identifiable=None):
    design, shown, chosen = _design(rows, directions, options)
    episodes = Counter(row.episode for row in rows)
    weight = np.asarray([(1. if row.corroborated_at is not None and row.corroborated_at <= now else row.strength)
                         * math.exp2((row.at - now) / (DAY * half_life)) / episodes[row.episode] for row in rows])
    center = np.zeros(len(directions) + BASE_FEATURES) if prior is None else prior
    parameters = center.copy()
    penalty = 1. if prior is None else 2.
    # Replay the same change serving will make. Placement and the incumbent
    # score belong to the broader fit and cannot win a context its own effect.
    frozen = None if identifiable is None else [True] * BASE_FEATURES + [not varies for varies in identifiable]
    for _ in range(48):
        check_cancellable_work()
        residual = _probability(design, shown, parameters)
        residual[np.arange(len(rows)), chosen] -= 1
        gradient = np.einsum('ijk,ij,i->k', design, residual, weight) + penalty * (parameters - center)
        if frozen is not None:
            gradient[frozen] = 0.
        if np.linalg.norm(gradient) < 1e-5:
            break
        parameters -= .7 * gradient / (weight.sum() + penalty)
    return parameters


def _gain(rows, directions, options, name, base, buckets):
    comparable = [row for row in rows if row.contexts.get(name) in buckets]
    if not comparable:
        return 0.
    # Average by date so a string of switches on one day cannot win the replay.
    gains = defaultdict(list)
    for row in comparable:
        design, shown, _ = _design([row], directions, options)
        baseline = _probability(design, shown, base)[0, row.selected]
        projected = _probability(design, shown, buckets[row.contexts[name]][0])[0, row.selected]
        gains[row.day].append(math.log(projected / baseline))
    return sum(sum(values) / len(values) for values in gains.values()) / len(gains)
