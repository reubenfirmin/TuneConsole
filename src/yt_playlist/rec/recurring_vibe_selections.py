"""Deliberate Home Vibe choices, captured before the temporary control expires."""
from collections import defaultdict
import json
import math

from yt_playlist.core.recurring_choice_contract import DIMENSIONS, MAX_CONTEXTS
from yt_playlist.library.listening_window import active_session, choice_timezone
from yt_playlist.rec import recurring_choice_fit, recurring_choices, vibe_presets

KIND = 'home_vibe_selection'
# The first control clears the current Vibe. It has no musical direction.
OPTIONS = tuple((index, {'vibe:' + preset: 1.})
                for index, preset in enumerate(vibe_presets.PRESETS, 2))
PRESETS = tuple(vibe_presets.PRESETS)


def _menu(visible, selected):
    """A missing or inconsistent impression supports only the selection itself."""
    if isinstance(visible, str) and len(visible) <= 512:
        try:
            visible = json.loads(visible)
        except ValueError:
            return []
    if not isinstance(visible, list) or len(visible) > len(PRESETS):
        return []
    last = 1
    for pair in visible:
        if not isinstance(pair, list) or len(pair) != 2:
            return []
        preset, slot = pair
        if (type(slot) is not int or not last < slot <= len(PRESETS) + 1
                or preset != PRESETS[slot - 2]):
            return []
        last = slot
    return visible if any(preset == selected for preset, _ in visible) else []


def record(store, selected, previous, now, *, visible=None):
    """Keep an explicit selection or clear in the existing player-event history."""
    if not selected and not previous:
        return
    from yt_playlist.library import mix_listening

    session = active_session(store, now)
    calendars = store.history.listening_calendars()
    timezone = calendars.get(int(session.account), choice_timezone(store)) if session else choice_timezone(store)
    observed = mix_listening.observed_context(store, now)
    started = session.started_at if session else None
    if observed.get('session_started_at') != started:
        observed = {}
    captured = recurring_choices.context(now, timezone, started_at=started,
        play_count=observed.get('session_plays'), previous_at=observed.get('last_play_at'),
        trajectory=observed.get('trajectory', ()))
    if 'session_plays' not in observed:
        captured['contexts'].pop('session_stage', None)
    store.player_events.record_steering('vibe:' + (selected or previous), 'mix_tapes',
        1 if selected else 0, now, session,
        context={'kind': KIND, 'selected': selected or None, 'captured': captured,
                 'visible': _menu(visible, selected)})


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
        menu = _menu(payload.get('visible'), selected) or [(selected, PRESETS.index(selected) + 2)]
        latest[episode] = (row, selected, captured, menu)
        active = episode
    result = []
    for episode, (row, selected, captured, menu) in latest.items():
        options = tuple(OPTIONS[slot - 2] for _, slot in menu)
        index = next(i for i, (preset, _) in enumerate(menu) if preset == selected)
        result.append(recurring_choice_fit.Choice(captured['day'], row['at'], str(episode),
            captured['contexts'], options, index, 1., row['at']))
    return sorted(result, key=lambda choice: (choice.day, choice.at))[-recurring_choice_fit.MAX_CHOICES:]


def developing(rows):
    """Report repeats without claiming a predictive contrast before validation."""
    by_situation = defaultdict(list)
    for row in rows:
        preset = PRESETS[row.options[row.selected][0] - 2]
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
                               **recurring_choice_fit.pattern_dates(choices)})
    return sorted(candidates, key=lambda item: (-item['days'], -item['choices'], item['situation'], item['preset']))[:16]


def fit(rows, *, now, half_life):
    """Compare like menus so scrolling cannot create a contextual preference."""
    menus = defaultdict(list)
    for row in rows:
        if len(row.options) > 1:
            menus[tuple(slot for slot, _ in row.options)].append(row)
    report = dict(choices=sum(map(len, menus.values())),
                  days=len({row.day for group in menus.values() for row in group}), contexts={})
    # Prefer the best-supported menu when two estimates describe one context.
    for group in sorted(menus.values(), key=lambda group: (-len({r.day for r in group}), -len(group))):
        # Shrinking the baseline toward a uniform prior can make a constant
        # choice look stronger in every time bucket. It has no contrast.
        if len({row.selected for row in group}) < 2:
            continue
        fitted = _fit_menu(group, now=now, half_life=half_life)
        for section in ('contexts', 'candidates'):
            for key, value in fitted.get(section, {}).items():
                entries = report.setdefault(section, {})
                if len(entries) < MAX_CONTEXTS:
                    entries.setdefault(key, value)
    for key in report['contexts']:
        report.get('candidates', {}).pop(key, None)
    return report


def _fit_menu(rows, *, now, half_life):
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
    for name in DIMENSIONS:
        for value in sorted({row.contexts.get(name) for row in training} - {None}):
            in_training = [row for row in training if row.contexts.get(name) == value]
            outside = [row for row in training if name in row.contexts and row.contexts[name] != value]
            if len({row.day for row in in_training}) < 2 or len({row.day for row in outside}) < 2:
                continue
            in_selection = [row for row in selection if row.contexts.get(name) == value]
            if not in_selection:
                continue
            expected = _shares(in_training, baseline)
            gain = _gain(in_selection, expected, baseline)
            if gain > 0:
                tested.append((gain, name, value, expected))
    if not tested:
        return report
    # Select the dimension before consulting the confirmation dates. Each
    # value (for example morning and afternoon) must then pass independently.
    _, dimension, _, _ = max(tested, key=lambda entry: entry[0])
    for _, name, value, expected in sorted(tested, key=lambda entry: -entry[0]):
        if len(report['contexts']) >= MAX_CONTEXTS:
            break
        if name != dimension:
            continue
        later = [row for row in holdout if row.contexts.get(name) == value]
        if len({row.day for row in later}) < 2:
            continue
        gain = _gain(later, expected, baseline)
        if gain > 0:
            _confirm_vibe(report, rows, name, value, gain, now, half_life)
    return report


def _confirm_vibe(report, rows, name, value, gain, now, half_life):
    matching = [row for row in rows if row.contexts.get(name) == value]
    if now - max(row.at for row in matching) >= 4 * half_life * recurring_choice_fit.DAY:
        return
    base = _shares(rows)
    shares = _shares(matching, base)
    cues = [next(iter(option)) for _, option in rows[0].options]
    effects = {cue: shares[index] - base[index]
               for index, cue in enumerate(cues) if abs(shares[index] - base[index]) > .001}
    if effects:
        key = name + '=' + value
        supported = {cue: share for cue, share in zip(cues, shares) if cue in effects}
        mass = sum(supported.values())
        report['contexts'][key] = {'choices': len(matching), **recurring_choice_fit.pattern_dates(matching),
            'effects': effects, 'shares': {cue: share / mass for cue, share in supported.items()},
            'aliases': {}, 'gain': min(1., gain)}
        report.get('candidates', {}).pop(key, None)


def _shares(rows, prior=None):
    size = len(rows[0].options)
    counts = [1. if prior is None else size * prior[index] for index in range(size)]
    for row in rows:
        counts[row.selected] += 1
    total = sum(counts)
    return [count / total for count in counts]


def _gain(rows, contextual, ordinary):
    by_day = defaultdict(list)
    for row in rows:
        by_day[row.day].append(math.log(contextual[row.selected] / ordinary[row.selected]))
    return sum(sum(values) / len(values) for values in by_day.values()) / len(by_day) if by_day else 0.
