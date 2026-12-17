"""The same listener features for earlier decisions and new candidates."""
from collections import defaultdict
from math import log1p

from yt_playlist.core.listening_calendar import day_at
from yt_playlist.rec import (dated_support, layers, listener_affinity, listener_appetite,
                             listener_familiarity, listener_fatigue)


LEVELS = ('recording', 'artist', 'release')
# Generated listening is the reference category, as in the replay.
SOURCES = ('album', 'playlist', 'unknown')


def feature_vector(origin, subjects):
    """Unknown exposure supplies no invented rejection or visible offer."""
    vector = [int(origin == name) for name in SOURCES]
    for affinity, appetite, fatigue, familiarity in subjects:
        # Confidence already scales the inferred scores and response deltas.
        # Its magnitude alone says nothing about liking a subject.
        vector.extend((affinity.get('score', 0.), appetite.get('score', 0.), fatigue.get('score', 0.),
                       log1p(familiarity.get('plays', 0)), log1p(familiarity.get('days', 0))))
        for estimate in (affinity, appetite):
            rates = estimate.get('response_rates', {})
            for name in ('complete', 'early', 'late', 'pause'):
                observed = rates.get(name)
                vector.append(observed['rate'] - observed['baseline'] if observed else 0.)
    return vector


def listener_dimensions(store, account, now, publication, *, playlist=None):
    """Share one snapshot between track decisions and their response forecasts."""
    return (listener_affinity.for_listener(store, account, now, publication=publication),
            listener_appetite.for_listener(store, account, now, playlist=playlist, publication=publication),
            listener_fatigue.for_listener(store, account, now, publication=publication),
            listener_familiarity.for_listener(store, account, now, publication=publication))


def candidate_inputs(store, account, now, publication, *, playlist=None, dimensions=None):
    if dimensions is None:
        dimensions = listener_dimensions(store, account, now, publication, playlist=playlist)

    def describe(key, artist, release, origin):
        return feature_vector(origin, ([model[level].get(subject, {}) for model in dimensions]
                                       for level, subject in zip(LEVELS, (key, artist, release))))
    return describe


def admit_prior(state, row, params):
    """Advance a dated listener snapshot only after the response was available."""
    key, artist, day = row['key'], row['artist'], row['day']
    account = row['account']
    state['latest'] = max(state.get('latest', ''), day)
    state.setdefault('recent', []).append(row)
    if row['next']:
        state.setdefault('next_at', row['at'])
    counts = state.setdefault('frequency', dict(recording={}, artist={}, release={}))
    listener_familiarity.observe_listen(counts, row, artist)
    # Carry only the explanation retained by the ordinary promotion test.
    votes = {}
    event = dict(account_id=account, identity_key=key, played_at=row['at'], measurement=row)
    listener_affinity.observe(votes, event, day, row['episode'], artist, params)
    for at, until, status in row['rating_changes']:
        state.setdefault('pending_marks', []).append(dict(
            account=account, key=key, artist=artist, episode=row['episode'], day=day_at(at, row['timezone']),
            at=at, until=until, status=status))
    _advance_votes(state, votes, day, params)


def _advance_votes(state, votes, day, params):
    horizon = params['recent_horizon_days']
    standing = state.setdefault('standing', {})
    for name, incoming in votes.items():
        recent, earned = standing.get(name, ({}, {}))
        standing[name] = dated_support._advance(incoming, horizon, day, earned, params, pending=recent)


def resolve_marks(state, cut, params):
    """Only commit lasting votes. Overlay reversible ones for this cutoff alone."""
    pending = []
    for mark in state.get('pending_marks', ()):
        if mark['until'] is not None and mark['until'] <= cut:
            continue
        if mark['at'] > cut or mark['until'] is not None:
            pending.append(mark)
        else:
            _apply_rating(state, mark, params)
    state['pending_marks'] = pending


def _apply_rating(state, mark, params):
    key, at, status = mark['key'], mark['at'], mark['status']
    marks = state.setdefault('marks', {})
    if key not in marks or marks[key]['observed_at'] <= at:
        marks[key] = dict(status=status, observed_at=at, source='action', day=mark['day'])
    votes = {}
    event = dict(account_id=mark['account'], identity_key=key, played_at=at, status=status)
    listener_affinity.observe(votes, event, mark['day'], mark['episode'], mark['artist'], params)
    _advance_votes(state, votes, mark['day'], params)


def historical_inputs(state, account, day, cut, rates, params):
    """Only the earlier, already resolved part of the worker stream is visible."""
    horizon = params['recent_horizon_days']
    since = cut - horizon * 86400
    recent = state['recent'] = [r for r in state.get('recent', ()) if r['at'] > since]
    if state.get('pending_marks'):
        state = dict(state, marks=state.get('marks', {}).copy(), standing=state.get('standing', {}).copy())
        for mark in state['pending_marks']:
            if mark['at'] <= cut:
                _apply_rating(state, mark, params)
    window = layers.ListeningWindow(cut, None, {None: (cut, cut)}, params['now_window_h'])
    marks = state.get('marks', {})
    actions = [dict(account=account, level='recording', key=key, source=m['status'], day=m['day'],
                    at=m['observed_at'], direction=1 if m['status'] == 'LIKE' else -1)
               for key, m in marks.items() if m['observed_at'] > since]
    current = dict(responses=recent, listener_actions=actions,
                   listener_artists={r['key']: r['artist'] for r in recent})
    rates['late']['observed_from'] = state.get('next_at')
    votes = listener_appetite.appetite_votes(current, account, rates, window, params)
    repeats = defaultdict(list)
    for subject, event in listener_fatigue._exposures(current, account, window, params):
        repeats[subject].append(event)
    cache = {}

    def dimensions(level, key):
        pair = level, key
        if pair not in cache:
            name = f'{account}:{level}:{key}'
            pending, earned = state.get('standing', {}).get(name, ({}, {}))
            units = earned or dated_support.graduate(pending, horizon, through=day, rules=params)
            row = listener_affinity._estimate(units, rates, window, account, params, state.get('latest'), horizon)
            if level == 'recording' and key in marks:
                listener_affinity._apply_mark(row, marks[key], window, account, params, horizon)
            known = state.get('frequency', {}).get(level, {}).get(key, {})
            cache[pair] = (listener_affinity.reliable_affinity(row, rates, params),
                           listener_appetite._estimate(votes[pair], rates, params) if pair in votes else {},
                           listener_fatigue._repeat_estimate(repeats[pair], rates, params) if pair in repeats else {},
                           dict(plays=known.get('plays', 0), days=len(known.get('dates', ()))))
        return cache[pair]

    def describe(row):
        keys = (row['key'], row['artist'], row['release'])
        return feature_vector(row['origin'], (dimensions(level, key) for level, key in zip(LEVELS, keys)))
    return describe
