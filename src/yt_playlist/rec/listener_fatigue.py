"""Temporary repeat pressure from measured listening, independent of affinity."""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict

from yt_playlist.core.history_policy import EXACT_TOLERANCE_S
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE
from yt_playlist.library import listening_window
from yt_playlist.library.listening_evidence import exposure_subjects
from yt_playlist.rec import listener_calibration, listener_confidence, rec_params
from yt_playlist.rec.transient_math import decay_weight


PARAMETERS = ('recent_horizon_days', 'play_halflife_d', 'now_gain', 'session_alpha',
              'session_halflife_h', 'fatigue_half_plays', 'skip_transient_w', *listener_confidence.PARAMETERS)


def _requested_starts(current):
    """Bind confirmed actions to a single measured occurrence, never a whole queue."""
    actions = [a for a in current['listener_actions'] if a['source'] == 'request' and 'start_at' in a]
    if not actions:
        return {}
    # Search acknowledges playback on the device clock, sometimes without
    # an account. Ambiguous starts across listeners cannot identify a replay.
    rows = current['responses']
    times = [r['at'] for r in rows]
    requests = {}
    for action in actions:
        at, owner, level = action['start_at'], action['account'], action['level']
        first = bisect_left(times, max(action['at'], at - EXACT_TOLERANCE_S))
        last = bisect_right(times, at + EXACT_TOLERANCE_S)
        field = 'key' if level == 'recording' else 'release'
        matches = [r['id'] for r in rows[first:last] if r[field] == action['key']
                   and (owner is None or r['account'] == owner)]
        if len(matches) == 1:
            requests[level, matches[0]] = action['action']
    return requests


def _exposures(current, account, window, params):
    """Walk the worker's ordered starts once, counting only other music as rest."""
    requests = _requested_starts(current)
    later, same = 0, Counter()
    for row in reversed(current['responses']):
        outcome = row['outcome']
        if row['account'] != account:
            continue
        at, key = row['at'], row['key']
        subjects = exposure_subjects(row, current['listener_artists'].get(key))
        if not subjects:
            continue
        timing = window.temporary_evidence(at, account, params['recent_horizon_days'])
        if not timing:
            continue
        # A quick skip is specific to the recording. It neither rests other
        # music nor implies that the entire album or artist is worn out.
        heard = outcome != 'skip'
        for level, subject in subjects:
            gap = later - same[level, subject]
            request = requests.get((level, row['id']))
            yield (level, subject), dict(timing, id=row['id'], at=at, day=row['day'], key=key,
                episode=row.get('episode', row['id']), values=row['values'],
                direction=-1 if outcome in ('skip', 'late_next') else 1,
                origin=row['origin'], outcome=outcome, request=request, intervening=gap,
                known_at=row['known_at'], age_s=window.now - at)
            if heard:
                same[level, subject] += 1
        if heard:
            later += 1


def _pressure(event, rates, params):
    age = event['age_s']
    weight = decay_weight(age, params['play_halflife_d'])
    if event['layer'] == 'now':
        weight *= 1 + params['now_gain']
    elif event['layer'] == 'today':
        carry = params['session_alpha'] * decay_weight(age, params['session_halflife_h'] / 24)
        weight *= 1 + params['now_gain'] * carry
    if event['outcome'] in ('skip', 'late_next'):
        channel = 'early' if event['outcome'] == 'skip' else 'late'
        weight *= 1 + listener_calibration.response_strength(rates, channel, params['skip_transient_w'])
    return weight * 2 ** (-event['intervening'] / params['fatigue_half_plays'])


def _repeat_estimate(events, rates, params):
    # Count active repeats, then retain just the last exposure per local
    # date. Completing a deliberate return starts a fresh run for its target.
    dates = set()
    evidence = []
    for event in events:
        if event['layer'] == 'now' or event['day'] not in dates:
            dates.add(event['day'])
            evidence.append(dict(event, contribution=_pressure(event, rates, params)))
        if event['request'] and event['outcome'] == 'completion':
            break
    pressure = sum(e['contribution'] for e in evidence)
    freshness = decay_weight(evidence[0]['age_s'], params['play_halflife_d'])
    detail = listener_confidence.assess(evidence, rates, params, freshness)
    raw = pressure / (1 + pressure)
    return dict(**detail, raw_score=raw, score=raw * detail['reliability']['weight'], evidence=evidence,
                refresh_at=min(e['layer_until'] for e in evidence))


def for_listener(store, account, now, *, publication=None):
    """Read the same current publication as appetite. Absence means no repeat pressure."""
    def read():
        result = dict(recording={}, artist={}, release={})
        document = publication if publication is not None else store.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
        current = document.get('current', {})
        if 'listener_actions' not in current or current['through'] > now:
            return result
        rates = document['calibration']['listeners'].get(str(account), {})
        window = listening_window.listening_window(store, now)
        params = rec_params.get_params(store, PARAMETERS)
        grouped = defaultdict(list)
        for subject, event in _exposures(current, account, window, params):
            grouped[subject].append(event)
        for (level, key), events in grouped.items():
            result[level][key] = _repeat_estimate(events, rates, params)
        return result
    return read() if publication is not None else store.memoized_read(('listener-fatigue', account, now), read)
