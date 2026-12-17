"""Taste Model readings over the current likeness groups Home serves."""
from functools import lru_cache
from hashlib import sha256
import math

import numpy as np

from yt_playlist.composition import listening_composition as layers
from yt_playlist.rec import rec_params
from yt_playlist.repos import live_group_queries


def prepared(store, *, shared=False):
    """Read current groups from the caller's SQL view."""
    read = lambda: current_head(store.conn)
    memoized = getattr(store, 'memoized_read', None)
    return memoized('current-group-head', read) if memoized is not None else read()


def available(store):
    """Check Home readiness without counting and decoding every group."""
    return live_group_queries.available(store.conn)


def current_head(conn):
    """Read the current flat partition without a publication generation."""
    groups = live_group_queries.definitions(conn)
    return {'groups': groups} if groups else None


def current_recording_groups(conn):
    """Use the same Library-scoped membership for Home and Taste readings."""
    return live_group_queries.recording_groups(conn)


def reading(now, recent, assignments, minimum, *, half=None, play_weights=None):
    weights, _, matched, total = _reading_weights(now, recent, assignments, minimum, half, play_weights)
    if total <= 0:
        return {}, matched, len(recent)
    # Keep the original denominator so decay and partial confidence survive normalization.
    return {group: weight / matched for group, weight in weights.items()}, matched, len(recent)


def _reading_weights(now, recent, assignments, minimum, half, play_weights):
    mapped = {key: at for key, at in recent.items() if key in assignments}
    weights = {}
    counts = {}
    total = 0.
    play_weights = play_weights or {}
    if len(mapped) >= minimum:
        for key, at in mapped.items():
            group = assignments[key]
            weight = (2 ** (-(now - at) / (half * 3600)) if half else 1) * play_weights.get(key, 1.)
            weights[group] = weights.get(group, 0) + weight
            counts[group] = counts.get(group, 0) + 1
            total += weight
    return weights, counts, len(mapped), total


def _shares(weights):
    total = sum(weights.values())
    return {group: weight / total for group, weight in weights.items()}


def mode_layers(store, now, preview, *, observed=False):
    half = rec_params.get_param(store, 'session_halflife_h')
    minimum = int(rec_params.get_param(store, 'now_min_events'))
    eligible = layers.layer_plays(store, now)
    plays = layers.observed_layer_plays(store, now) if observed else eligible
    needed = eligible.current.keys() | eligible.today.keys() | plays.current.keys() | plays.today.keys()
    members = live_group_queries.member_keys(store.conn, needed) if needed else {}
    facts = layer_facts(now, preview, members, plays, half=half, minimum=minimum, observed=observed)
    if observed:
        current, today = leaf_readings(now, preview, members, eligible, minimum, half)
        facts['recommendation_evidence'] = {
            'now': {'matched': current[1], 'qualified': bool(current[0])},
            'session': {'matched': today[1], 'qualified': bool(today[0])},
        }
    return facts


def leaf_readings(now, head, members, plays, minimum, half):
    return (reading(now, plays.current, members, minimum, play_weights=plays.current_weights),
            reading(now, plays.today, members, minimum, half=half, play_weights=plays.today_weights))


def group_readings(store, now, head):
    """Project the two listening windows onto current group membership."""
    plays = layers.layer_plays(store, now)
    minimum = int(rec_params.get_param(store, 'now_min_events'))
    members = (live_group_queries.member_keys(store.conn, plays.current.keys() | plays.today.keys())
               if head else {})
    return leaf_readings(now, head, members, plays, minimum, rec_params.get_param(store, 'session_halflife_h'))


def group_prior_source(store, current, today):
    gain = rec_params.get_param(store, 'now_gain')
    if current and gain:
        return 'now', current, gain
    return 'session', today, rec_params.get_param(store, 'session_alpha')


def listening_windows(store, now, head):
    """Small group-recommendation status for Recent & Learning."""
    current, today = group_readings(store, now, head)
    observed = layers.observed_layer_plays(store, now)
    source, shares, gain = group_prior_source(store, current[0], today[0])
    return {
        'has_groups': head is not None,
        'minimum': int(rec_params.get_param(store, 'now_min_events')),
        'active': source if shares and gain else None,
        'now': {'heard': observed.current_count if observed.current_count is not None else len(observed.current),
                'matched': current[1], 'qualified': bool(current[0]),
                'enabled': bool(rec_params.get_param(store, 'now_gain'))},
        'session': {'heard': observed.today_count if observed.today_count is not None else len(observed.today),
                    'matched': today[1], 'qualified': bool(today[0]),
                    'enabled': bool(rec_params.get_param(store, 'session_alpha'))},
    }


def layer_facts(now, preview, members, plays, *, half, minimum, observed=False):
    visible_groups = [group for group in preview['groups'] if group.get('display', True)]
    visible = {group['group_id'] for group in visible_groups}
    assignments = {key: group for key, group in members.items() if group in visible}
    if visible_groups and all('size' in group for group in visible_groups):
        sizes = {group['group_id']: group['size'] for group in visible_groups if group['size']}
    else:
        sizes = {}
        for gid in assignments.values():
            sizes[gid] = sizes.get(gid, 0) + 1
    modes = [{'mode_id': g['group_id'], 'label': g['name'], 'size': sizes[g['group_id']]}
             for g in preview['groups'] if g['group_id'] in sizes]
    def segments(shares):
        return [{**m, 'share': shares[m['mode_id']], 'color_idx': i}
                for i, m in enumerate(modes) if shares.get(m['mode_id'])]

    def window(recent, play_weights, half=None):
        weights, counts, matched, _ = _reading_weights(
            now, recent, assignments, 1 if observed else minimum, half, play_weights)
        parts = segments(_shares(weights))
        for part in parts:
            gid = part['mode_id']
            part.update(tracks=counts[gid], weight=weights[gid])
        total = len(recent)
        return ({'segments': sorted(parts, key=lambda part: -part['share']), 'n': matched},
                {'mapped': matched, 'total': total, 'coverage': matched / total if total else 0.})

    current, now_evidence = window(plays.current, plays.current_weights)
    session, today_evidence = window(plays.today, plays.today_weights, half)
    total = sum(sizes.values())
    return {'adaptive': True, 'modes': modes, 'styles_current': True, 'min_events': minimum,
            'now': current, 'session': {**session, 'halflife_h': half},
            'permanent': {'segments': segments(_shares(sizes)), 'n': total},
            'evidence': {'now': now_evidence, 'session': today_evidence}}


def _betacf(a, b, x):
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    if abs(d) < 1e-30:
        d = 1e-30
    d = 1.0 / d
    h = d
    for m in range(1, 201):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-30:
            d = 1e-30
        c = 1.0 + aa / c
        if abs(c) < 1e-30:
            c = 1e-30
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-30:
            d = 1e-30
        c = 1.0 + aa / c
        if abs(c) < 1e-30:
            c = 1e-30
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-11:
            break
    return h


def _betainc(a, b, x):
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def _beta_quantile(a, b, p):
    lo, hi = 0.0, 1.0
    for _ in range(44):
        mid = 0.5 * (lo + hi)
        if _betainc(a, b, mid) < p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


@lru_cache(maxsize=2048)
def _beta_band(alpha, beta):
    return _beta_quantile(alpha, beta, 0.1), _beta_quantile(alpha, beta, 0.9)


def choice_facts(now, preview, state, *, parameters, window):
    if (state.get('generation') != preview.get('generation')
            or state.get('parameters') != parameters
            or state.get('at', now) > now
            or state.get('expires_at') is not None and now >= state['expires_at']):
        state = {}
    stats = {r['group_id']: r for r in state.get('rows', [])}
    rows = []
    for color, group in enumerate(g for g in preview['groups'] if g.get('display')):
        gid = group['group_id']
        row = stats.get(gid, {})
        alpha, beta = row.get('alpha', 1), row.get('beta', 1)
        offered, picked = row.get('offered', 0), row.get('picked', 0)
        low, high = _beta_band(round(float(alpha), 6), round(float(beta), 6)) if offered else (.1, .9)
        rows.append({'mode_id': gid, 'label': group['name'], 'color_idx': color,
                     'offered': offered, 'picked': picked, 'has_evidence': bool(offered),
                     'days': row.get('days', 0),
                     'alpha': alpha, 'beta': beta, 'estimate': alpha / (alpha + beta),
                     'low': float(low), 'high': float(high),
                     'profile': {'title': group['name'], 'size': group['size'], 'current': True,
                                 'genres': [], 'eras': [], 'sound': []}})
    strongest = sorted((r for r in rows if r['picked']), key=lambda r: -r['low'])[:3]
    return {'adaptive': True, 'rows': rows, 'strongest': strongest, 'contrast': None,
            'offered': state.get('offered', 0), 'picked': state.get('picked', 0),
            'window_days': window}
