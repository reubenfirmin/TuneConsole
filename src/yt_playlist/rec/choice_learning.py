"""Bounded context influence from deliberate choices, separate from organic track learning."""
import time

from yt_playlist.library.listening_window import choice_timezone, listening_window
from yt_playlist.rec import rec_params
from yt_playlist.rec.layers import calendar_window


def interest_key(row):
    if row['format'] == 'mixes':
        return ('mixes', row.get('descriptor_id'))
    return (row["format"], row.get("basis"), row.get("mode_id"), row.get("intent"),
            row["option_id"] if row["format"] == "albums" or row.get("mode_id") is None else None)


def has_standing_support(row, required_days):
    return (min(row['days'], row['episodes']) >= required_days
            and row.get('sustained', True))


def contexts(store, now=None):
    now = time.time() if now is None else now
    return store.memoized_read(('choice-contexts', now), lambda: _contexts(store, now))


def _contexts(store, now):
    projection = store.rec_proposals.get_proposals("choice_interests") or {}
    return list(_weighted_contexts(store, projection, now))


def _weighted_contexts(store, projection, now):
    if not projection.get('contexts'):
        return
    parameters = {name: rec_params.get_param(store, name) for name in (
        'now_gain', 'now_window_h', 'session_alpha', 'session_halflife_h',
        'choice_recent_w', 'choice_halflife_d', 'choice_saved_w', 'choice_saved_days', 'recent_horizon_days')}
    window = listening_window(store, now)
    day = calendar_window(now, choice_timezone(store))
    yield from weighted_contexts(projection, now, parameters, window=window, day=day)


def weighted_contexts(projection, now, parameters, *, window, day):
    """Read verified contexts using the clock policy recorded with the projection."""
    for latest in projection.get("contexts", []):
        if latest['format'] == 'radio':
            continue
        if latest['format'] == 'mixes' and latest.get('descriptor_id') is None:
            continue  # Old selected-track projections are not broad descriptor evidence.
        if latest["at"] > now:
            continue
        age = max(0, now - latest["at"])
        # Rerenders cannot supply one unit per decision or track.
        support = latest["episode_support"]
        account = latest.get('choice_account_id')
        start = latest.get('choice_start_at')
        stage = window.stage(latest['at'], account, day_start=day[0] if account is None else None,
                             session_at=start if start is not None and start <= now else None)
        weights = dict.fromkeys(('now', 'session', 'recent', 'saved'), 0.)
        if stage == 'now':
            weights['now'] = support * parameters['now_gain']
        elif stage == 'today':
            weights['session'] = support * parameters['session_alpha'] * 2 ** (
                -age / (3600 * parameters['session_halflife_h']))
        elif has_standing_support(latest, parameters['choice_saved_days']):
            weights['saved'] = support * parameters['choice_saved_w']
        elif age <= 86400 * parameters['recent_horizon_days']:
            weights['recent'] = support * parameters['choice_recent_w'] * 2 ** (
                -age / (86400 * parameters['choice_halflife_d']))
        if not any(weights.values()):
            continue
        yield {**latest, "layer_weights": weights, "weight": sum(weights.values())}
