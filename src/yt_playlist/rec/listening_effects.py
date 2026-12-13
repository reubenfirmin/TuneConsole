"""Explain isolated listening adjustments without fitting a second recommendation model."""
import math

from yt_playlist.rec import group_learning, score_weights


def _positions(scores):
    """Equal scores have equal positions; a tie breaker is not a listening effect."""
    result, position, previous = {}, 0, None
    for index, (key, score) in enumerate(sorted(scores.items(), key=lambda item: (-item[1], item[0])), 1):
        if previous is None or score != previous:
            position = index
        result[key], previous = position, score
    return result


def rank_effects(keys, components, multipliers, allowed, *, cap):
    """Remove only the named additive term, retaining every other captured input.

    Apply the production percentile/axis transformation again BEFORE ranking.
    Subtracting a listening delta from a final percentile would invent movement.
    The comparison population is fixed and Library scoped; positions describe the
    ranking input, before a feature adds variety, availability and sequencing.
    """
    combined = {key: float(components['combined'][i]) for i, key in enumerate(keys)}
    final = score_weights.axis_adjusted_scores(combined, multipliers, cap)
    current = _positions({key: score for key, score in final.items() if key in allowed})
    effects = {}
    for window in ('now', 'session'):
        without = {key: combined[key] - float(components[window][i]) for i, key in enumerate(keys)}
        before = score_weights.axis_adjusted_scores(without, multipliers, cap)
        positions = _positions({key: score for key, score in before.items() if key in current})
        moved = [key for key in current if current[key] != positions[key]]
        raised = sorted((key for key in moved if current[key] < positions[key]),
                        key=lambda key: (current[key], -(positions[key] - current[key]), key))
        lowered = sorted((key for key in moved if current[key] > positions[key]),
                         key=lambda key: (positions[key], -(current[key] - positions[key]), key))
        # Percentile recalibration can move an untouched song's relative score,
        # so explanations must use final scorer output, not its additive term.
        effects[window] = {
            'total': len(current), 'moved': len(moved),
            'adjusted': any(not math.isclose(combined[key], without[key], rel_tol=1e-9, abs_tol=1e-12)
                            for key in current),
            'up': [{'key': key, 'before': positions[key], 'after': current[key],
                    'cause': 'score' if final[key] > before[key] else 'others'} for key in raised[:3]],
            'down': [{'key': key, 'before': positions[key], 'after': current[key],
                      'cause': 'score' if final[key] < before[key] else 'others'} for key in lowered[:3]],
        }
    return effects


def mix_effects(head, state, preferences, source, shares, gain):
    """Compare normalized selection weights, not probabilities of hearing a song.

    NOW takes precedence for choosing musical areas. TODAY is a fallback here,
    unlike the de-duplicated additive TODAY term in song ranking. Holding other
    inputs fixed means removing NOW does not silently activate that fallback.
    """
    baseline = group_learning.allocation(head, state, preferences)
    adjusted = group_learning.allocation(head, state, {
        gid: weight * (1. + gain * shares.get(gid, 0.)) for gid, weight in preferences.items()})
    groups = {group['group_id']: group for group in head['groups']}
    changed = sorted((gid for gid in baseline
                      if not math.isclose(baseline[gid], adjusted[gid], rel_tol=1e-9, abs_tol=1e-12)),
                     key=lambda gid: (-abs(adjusted[gid] - baseline[gid]), gid))
    rows = [{'id': gid, 'label': groups[gid]['name'],
             'before': baseline[gid] * 100, 'after': adjusted[gid] * 100,
             'keys': groups[gid].get('rep_keys', [])[:2]} for gid in changed[:3]]
    maximum = max((max(row['before'], row['after']) for row in rows), default=1.)
    for row in rows:
        row['before_width'] = row['before'] / maximum * 100
        row['after_width'] = row['after'] / maximum * 100
    return {window: {'rows': rows if window == source and gain else [],
                     'active': bool(shares and gain and window == source),
                     'superseded': bool(window == 'session' and source == 'now' and shares and gain)}
            for window in ('now', 'session')}


def listening_details(observed, accepted, members, *, active, superseded, enabled, minimum, has_groups):
    rows = []
    for key in sorted(observed, key=lambda key: (-observed[key], key)):
        if key not in accepted:
            note = 'This play has no confirmed completion yet.'
        elif not enabled:
            note = 'This listening adjustment is turned off.'
        elif superseded:
            note = 'Now takes priority when choosing the music for mixes.'
        elif not has_groups:
            note = 'Similar music has not been organized for choosing mixes yet.'
        elif key not in members:
            note = 'Not yet matched to similar music for choosing mixes.'
        elif not active:
            note = f'Matched to similar music. This adjustment starts after {minimum} different matched songs.'
        else:
            note = 'Used to choose the music for mixes.'
        rows.append({'key': key, 'note': note})
    return rows
