"""Explain isolated listening adjustments without fitting a second recommendation model."""
import math

from yt_playlist.rec import group_learning


def mix_effects(head, state, preferences, source, shares, gain):
    """Compare normalized selection weights, not probabilities of hearing a song.

    NOW takes precedence for choosing musical areas. Holding other inputs fixed
    means removing NOW does not silently activate that fallback.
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


def listening_details(observed, accepted, members, *, active, superseded, enabled, minimum, has_groups, current=()):
    rows = []
    for key in sorted(observed, key=lambda key: (-observed[key], key)):
        if key not in accepted:
            note = 'This play has no confirmed completion yet.'
        elif key in current:
            note = 'This play is still in Now.'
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
