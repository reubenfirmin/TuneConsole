"""Deliberate Home Vibe choices, captured before the temporary control expires."""
from collections import defaultdict
import json
import math

from yt_playlist.library.listening_window import active_session, choice_timezone
from yt_playlist.rec import recurring_choice_fit, recurring_choices, vibe_presets

KIND = 'home_vibe_selection'
OPTIONS = tuple((index, {'vibe:' + preset: 1.})
                for index, preset in enumerate(vibe_presets.PRESETS, 1))
PRESETS = tuple(vibe_presets.PRESETS)


def record(store, selected, previous, now):
    """Keep an explicit selection or clear in the existing player-event history."""
    if not selected and not previous:
        return
    session = active_session(store, now)
    calendars = store.history.listening_calendars()
    timezone = calendars.get(int(session.account), choice_timezone(store)) if session else choice_timezone(store)
    captured = recurring_choices.context(now, timezone,
                                          started_at=session.started_at if session else None)
    store.player_events.record_steering('vibe:' + (selected or previous), 'mix_tapes',
        1 if selected else 0, now, session,
        context={'kind': KIND, 'selected': selected or None, 'captured': captured})


def observations(store, since, now):
    """One latest explicit decision per local day and listening episode."""
    latest, active = {}, None
    for row in store.player_events.steering_observations(since, now):
        try:
            payload = json.loads(row['payload'] or 'null')
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get('kind') != KIND:
            continue
        captured = payload.get('captured')
        if (not isinstance(captured, dict) or not isinstance(captured.get('day'), str)
                or not isinstance(captured.get('contexts'), dict)):
            continue
        selected = payload.get('selected')
        if selected is not None and selected not in PRESETS:
            continue
        if selected is None:
            # Clearing the current control cancels its last choice, even if
            # the clock crossed midnight or playback changed meanwhile.
            # Consume it once so another clear cannot erase an older episode.
            if active is not None:
                latest.pop(active, None)
                active = None
            continue
        # A stream can run across midnight. Its session still groups repeat
        # clicks, but a choice on the next local day is a new observation.
        episode = (row['account_id'], captured['day'],
                   row['session_started_at'] if row['session_started_at'] is not None
                   else captured['contexts'].get('hour'))
        latest[episode] = (row, selected, captured)
        active = episode
    result = []
    for episode, (row, selected, captured) in latest.items():
        result.append(recurring_choice_fit.Choice(captured['day'], row['at'], str(episode),
            captured['contexts'], OPTIONS, PRESETS.index(selected), 1., row['at']))
    return sorted(result, key=lambda choice: (choice.day, choice.at))[-recurring_choice_fit.MAX_CHOICES:]


def developing(rows):
    """Report repeats without claiming a predictive contrast before validation."""
    by_situation = defaultdict(list)
    for row in rows:
        preset = PRESETS[row.selected]
        for name in ('hour_wide', 'hour', 'day_type'):
            if value := row.contexts.get(name):
                by_situation[preset, name + '=' + value].append(row)
    candidates, seen = [], set()
    for (preset, situation), choices in by_situation.items():
        days = len({row.day for row in choices})
        support = preset, frozenset((row.day, row.episode) for row in choices)
        if days >= 2 and len({row.episode for row in choices}) >= 2 and support not in seen:
            # The same choices can fit several overlapping clock windows. Keep
            # their broader window once, without merging different evidence.
            seen.add(support)
            candidates.append({'preset': preset, 'situation': situation, 'choices': len(choices),
                               'days': days})
    return sorted(candidates, key=lambda item: (-item['days'], -item['choices'], item['situation'], item['preset']))[:16]


def fit(rows, *, now, half_life):
    """Compare a context's preset choices with usual choices on later dates."""
    report = recurring_choice_fit.fit(rows, now=now, half_life=half_life)
    splits = recurring_choice_fit.date_splits(rows)
    if splits is None:
        return report
    training, selection, holdout, _ = splits
    if not training or not selection or not holdout:
        return report
    baseline = _shares(training)
    tested = []
    for name in ('hour', 'hour_wide', 'day_type', 'hour_day_type', 'session_stage'):
        for value in {row.contexts.get(name) for row in training} - {None}:
            in_training = [row for row in training if row.contexts.get(name) == value]
            outside = [row for row in training if row.contexts.get(name) != value]
            if len({row.day for row in in_training}) < 2 or len({row.day for row in outside}) < 2:
                continue
            in_selection = [row for row in selection if row.contexts.get(name) == value]
            in_holdout = [row for row in holdout if row.contexts.get(name) == value]
            if not in_selection or len({row.day for row in in_holdout}) < 2:
                continue
            expected = _shares(in_training, baseline)
            if _gain(in_selection, expected, baseline) <= 0 or _gain(in_holdout, expected, baseline) <= 0:
                continue
            tested.append((_gain(in_holdout, expected, baseline), name, value))
    if not tested:
        return report
    _, name, value = max(tested)
    matching = [row for row in rows if row.contexts.get(name) == value]
    if now - max(row.at for row in matching) >= 4 * half_life * recurring_choice_fit.DAY:
        return report
    base = _shares(rows)
    shares = _shares(matching, base)
    effects = {'vibe:' + preset: max(-1., min(1., shares[index] - base[index]))
               for index, preset in enumerate(PRESETS) if abs(shares[index] - base[index]) > .001}
    if effects:
        key = name + '=' + value
        mass = sum(shares[PRESETS.index(cue.removeprefix('vibe:'))] for cue in effects)
        report['contexts'][key] = {'choices': len(matching), 'days': len({row.day for row in matching}),
            'effects': effects, 'shares': {'vibe:' + preset: shares[index]
                                          / mass for index, preset in enumerate(PRESETS)
                                          if 'vibe:' + preset in effects},
            'aliases': {}, 'gain': min(1., _gain([row for row in holdout if row.contexts.get(name) == value],
                                                 _shares([row for row in training if row.contexts.get(name) == value],
                                                         baseline), baseline))}
        report.get('candidates', {}).pop(key, None)
    return report


def _shares(rows, prior=None):
    # A prior equivalent to six choices keeps a handful of clicks from looking certain.
    counts = [1. if prior is None else 6 * prior[index] for index in range(len(PRESETS))]
    for row in rows:
        counts[row.selected] += 1
    total = sum(counts)
    return [count / total for count in counts]


def _gain(rows, contextual, ordinary):
    by_day = defaultdict(list)
    for row in rows:
        by_day[row.day].append(math.log(contextual[row.selected] / ordinary[row.selected]))
    return sum(sum(values) / len(values) for values in by_day.values()) / len(by_day) if by_day else 0.
