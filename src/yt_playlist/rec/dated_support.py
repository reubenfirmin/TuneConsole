"""Daily evidence and promotion rules shared by the listening worker and its estimates."""
from datetime import date, timedelta

from yt_playlist.rec import rec_params


RULE_NAMES = ('permanent_days', 'permanent_support', 'permanent_play', 'permanent_generated',
              'permanent_fade_days', 'permanent_gain', 'permanent_scale',
              'source_w_like', 'source_w_like_synced', 'source_w_feedback', 'source_w_vibe',
              'album_saved_weight', 'album_feedback_weight')
DEFAULTS = {name: rec_params.PARAMS_BY_NAME[name].default for name in RULE_NAMES}
MAX_DAYS = rec_params.PARAMS_BY_NAME['recent_horizon_days'].max


def add_support(units, day, episode, amount, evidence=None, *, bounded=True):
    """Keep at most one vote per listening day and per episode for each facet."""
    if amount <= 0:
        return
    unit = [episode, amount] if evidence is None else [episode, amount, evidence]
    for known_day, known in units.items():
        if known[0] == episode:
            if _priority(known) < _priority(unit):
                units[known_day] = unit
            return
    if day not in units or _priority(units[day]) < _priority(unit):
        units[day] = unit
    if bounded and len(units) > MAX_DAYS:
        # Preserve the range of dated support and prioritize deliberate evidence.
        oldest, latest = min(units), max(units)
        remove = min((day for day in units if day not in (oldest, latest)),
                     key=lambda day: (units[day][1], day))
        del units[remove]


def _priority(unit):
    event = unit[2] if len(unit) > 2 else {}
    return unit[1], event['at'] if 'direction' in event else 0.


def _direction(unit):
    return unit[2].get('direction', 1) if len(unit) > 2 else 1


def _deliberate(unit):
    event = unit[2] if len(unit) > 2 else {}
    if event.get('source') in ('Play', 'Completed generated play'):
        return False
    return 'direction' in event or unit[1] >= 1.


def reading(units, rules=DEFAULTS, *, latest=None, horizon=None):
    balance = sum(unit[1] * _direction(unit) for unit in units.values())
    support = abs(balance)
    direction = (balance > 0.) - (balance < 0.)
    agreeing = {day: unit for day, unit in units.items() if _direction(unit) == direction}
    days = len(agreeing)
    span = (date.fromisoformat(max(agreeing)) - date.fromisoformat(min(agreeing))).days if days else 0
    deliberate = sum(_deliberate(unit) for unit in agreeing.values())
    needed, threshold = rules['permanent_days'], rules['permanent_support']
    reason = ('independent days' if days < needed else 'net support' if support < threshold else 'qualified')
    # Time away from the player is unknown. Age established interests against
    # actual later listening, preserving the original dated votes for replay.
    fade = 1.
    if latest and agreeing and horizon:
        age = (date.fromisoformat(latest) - date.fromisoformat(max(agreeing))).days
        fade = 2 ** (-max(0, age - horizon) / rules['permanent_fade_days'])
    ready = reason == 'qualified'
    return {'days': days, 'span_days': span, 'support': support, 'deliberate_days': deliberate,
            'direction': direction, 'opposing_days': len(units) - days,
            'last_day': max(units) if units else None,
            'progress': min(1., days / needed, support / threshold),
            'reason': reason, 'retained': fade, 'required_days': needed, 'required_support': threshold,
            'weight': 1. + direction * rules['permanent_gain'] * fade * support /
                      (support + rules['permanent_scale']) if ready else 1.}


def _first_day(through, horizon):
    return (date.fromisoformat(through) - timedelta(days=horizon - 1)).isoformat()


def _available(day, unit):
    event = unit[2] if len(unit) > 2 else {}
    return max(day, event.get('known_day', day))


def _advance(days, horizon, through, prior, rules=DEFAULTS, *, pending=None):
    """Fold independent listening days forward. Never pool expired pending votes.

    Keep the bounded explanation only after a qualifying window. A later
    opposing vote can neutralize the preference. A fresh run of support is
    then required. A completed replay can be resumed from its earned votes.
    """
    recent, earned = dict(pending or {}), dict(prior or {})
    for known, day, unit in sorted((_available(day, unit), day, unit) for day, unit in days.items()):
        # Collection enforces the instant cutoff. A listener east of the
        # machine can already be on tomorrow's calendar day.
        first = _first_day(known, horizon)
        recent = {d: vote for d, vote in recent.items() if d >= first}
        if day < first:
            continue
        add_support(recent, day, *unit)
        if earned:
            add_support(earned, day, *unit)
            if reading(earned, rules)['weight'] == 1.:
                earned.clear()
        if not earned and reading(recent, rules)['weight'] != 1.:
            earned = dict(recent)
    if through:
        first = _first_day(through, horizon)
        recent = {d: vote for d, vote in recent.items() if d >= first}
    return recent, earned


def graduate(days, horizon, *, through=None, prior=None, rules=DEFAULTS):
    recent, earned = _advance(days, horizon, through, prior, rules)
    return earned or recent
