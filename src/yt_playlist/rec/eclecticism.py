"""Musical spread relative to the supported Library-plus-Discovery corpus.

Reference percentiles put unlike measurement scales on comparable footing.
Interest weights describe taste; evidence coverage controls each channel's
influence. The reference is shared by all layers, never fitted to their range.
"""
from collections import defaultdict
from dataclasses import dataclass, field
import time

import numpy as np

from yt_playlist.core.history_policy import EXACT_TOLERANCE_S
from yt_playlist.rec import musical_profiles, vibe_intensity
from yt_playlist.rec.listening_calculations import number
from yt_playlist.rec.listening_dates import day, midnight, timezone_name
from yt_playlist.util import genre_map

YEAR_S = 365 * 86400
AXES = (
    ('style', 'Genre & style', ()),
    ('rhythm', 'Rhythm & tempo', ('tempo', 'groove')),
    ('energy', 'Energy & density', ('intensity', 'audio_intensity', 'aggression', 'relaxed', 'density')),
    ('mood', 'Mood', ('happiness', 'sadness')),
    ('acoustic', 'Acoustic character', ('acoustic',)),
    ('voice', 'Voice & instruments', ('instrumental',)),
)


def _signature(row):
    return row['account_id'], row.get('video_id'), (row.get('playlist_ytm_id') or '').removeprefix('RDAMPL')


@dataclass
class _Progress:
    play: dict
    before: dict | None = None
    paused: bool = False
    muted: bool = False
    spans: dict = field(default_factory=lambda: defaultdict(list))

    def observe(self, event, zone, since):
        position = event.get('position')
        at, before = event['at'], self.before
        if number(position) and position >= 0:
            if before is not None and not self.paused and not self.muted:
                elapsed, advance = at-before['at'], position-before['position']
                # Seeks and suspended/missing heartbeats cannot establish heard time.
                if 0 < elapsed <= 45 and 0 <= advance <= elapsed*1.25+2:
                    seconds = min(elapsed, advance)
                    start_at = max(before['at'], since, self.play['played_at'])
                    if start_at < at and seconds > 0:
                        boundary = midnight(at, zone)
                        split = max(start_at, boundary)
                        start_position = position-seconds*(at-start_at)/elapsed
                        split_position = position-seconds*(at-split)/elapsed
                        if split > start_at:
                            self.spans[day(start_at, zone)].append((start_position, split_position))
                        if at > split:
                            self.spans[day(at, zone)].append((split_position, position))
            self.before = event
        else:
            self.before = None
        if event['kind'] == 'state':
            if event.get('playback_state') is not None or event.get('paused') is not None:
                self.paused = event.get('playback_state') == 'paused' or event.get('paused') == 1
        if event['kind'] == 'volume':
            self.muted = event.get('volume') == 0

    def seconds(self):
        result = {}
        for date, spans in self.spans.items():
            until = total = 0.
            for start, end in sorted(spans):
                total += max(0., end-max(start, until))
                until = max(until, end)
            result[date] = total
        return result


def listening_weights(plays, events, now, *, zone='UTC', durations=None):
    """Heard fractions, capped once per recording/local day across all sources.

    Starts/imported sightings supply no invented duration. At least 30 seconds
    (or half a short recording) establishes continued listening. Modern audible
    duration sets the total; matched native progress retains its local-day
    allocation, so confirming that audio neither counts it twice nor moves it
    across midnight. Generated and deliberately selected playback are identical.
    """
    since, zone = now-YEAR_S, timezone_name(zone)
    plays = sorted((dict(play) for play in plays if since <= play['played_at'] <= now),
                   key=lambda play: (play['played_at'], play['id']))
    starts = iter(plays)
    next_start, active, ticks, progress = next(starts, None), {}, {}, {}
    for event in events:
        if event['at'] > now:
            break
        signature = _signature(event)
        while next_start is not None and next_start['played_at'] <= event['at']:
            key = _signature(next_start)
            current = _Progress(next_start)
            tick = ticks.get(key)
            if tick is not None and next_start['played_at']-tick['at'] <= EXACT_TOLERANCE_S:
                current.before = tick
            # Local events without a video use their persisted audible duration.
            if next_start.get('video_id') and next_start.get('live'):
                active[key] = current
                progress[next_start['id']] = current
            next_start = next(starts, None)
        if event['kind'] == 'listen_start':
            # The start observation can arrive at the exact capture timestamp.
            current = active.get(signature)
            if current is not None and event['at']-current.play['played_at'] <= EXACT_TOLERANCE_S:
                current.before = None
            else:
                active.pop(signature, None)
            ticks.pop(signature, None)
            continue
        current = active.get(signature)
        if current is not None:
            current.observe(event, zone, since)
        if event['kind'] == 'tick':
            ticks[signature] = event
        if event['kind'] in ('track_exit', 'ended', 'bye'):
            active.pop(signature, None)
            ticks.pop(signature, None)

    daily, qualified, measured = defaultdict(float), set(), 0
    for idx, play in enumerate(plays):
        if idx and idx % 512 == 0:
            time.sleep(0)
        duration = play.get('track_duration') or (durations or {}).get(play['identity_key'])
        if not number(duration) or duration <= 0:
            continue
        current = progress.get(play['id'])
        seconds = current.seconds() if current is not None else {}
        audible = play.get('audible_s')
        if number(audible) and audible >= 0:
            total = sum(seconds.values())
            heard = min(duration, audible)
            if total > 0:
                seconds = {date: amount*heard/total for date, amount in seconds.items()}
            else:
                seconds = {day(play['played_at'], zone): heard}
        elif play.get('local_completed_at') is not None and play['local_completed_at'] <= now:
            # A retained completion establishes at least 85%, not a full listen.
            seconds = {day(play['played_at'], zone): .85*duration}
        total = sum(seconds.values())
        if total > 0:
            measured += 1
        if total < min(30., duration/2):
            continue
        qualified.add(play['id'])
        for date, heard in seconds.items():
            daily[(play['identity_key'], date)] += heard/duration
    weights = defaultdict(float)
    for (key, _date), fraction in daily.items():
        weights[key] += min(1., fraction)
    return dict(weights), {'plays': len(plays), 'measured_plays': measured,
                           'qualified_plays': len(qualified), 'recordings': len(weights)}


def normalized(weights):
    weights = {key: float(value) for key, value in weights.items() if number(value) and value > 0}
    total = sum(weights.values())
    return {key: value/total for key, value in weights.items()} if total else {}


def interests(likes, listening):
    channels = [channel for channel in (normalized(dict.fromkeys(likes, 1.)), normalized(listening)) if channel]
    combined = defaultdict(float)
    for channel in channels:
        for key, weight in channel.items():
            combined[key] += weight/len(channels)
    return dict(combined)


def sound(profile):
    """Only independent recording evidence; genre priors/artist estimates add no axes."""
    result = {}
    for name in musical_profiles.DIMENSIONS:
        value, support = musical_profiles.dimension(profile, name)
        detail = profile.get('dimensions', {}).get(name) or {}
        if value is not None and musical_profiles.independent(detail):
            result[name] = (value, support*.5 if detail.get('conflict') else support)
    # Suitability for Energize/Release and a provider's intensity classifier
    # are different measurements. Compare each within its own reference pool.
    measured = {key: fit for key, fit in profile.get('vibes', {}).get('fits', {}).items()
                if fit.get('source') == 'audio_measurement'}
    intensity = vibe_intensity.ensemble(measured)
    if intensity is not None:
        result['audio_intensity'] = (intensity['score'], intensity['support'])
    return result


def _reference(features):
    """Support-weighted empirical ranks; rare extremes cannot set the scale.

    Equal values retain equal ranks. Linear dimensions span 0..1; tempo ranks
    stay on a circle so half/double time remains the same rhythmic position.
    """
    result = defaultdict(dict)
    for name in {name for values in features.values() for name in values}:
        rows = [(key, value, support) for key, values in features.items()
                if name in values for value, support in [values[name]] if support > 0]
        if name == 'tempo':
            rows = [(key, round(float(np.log2(30+270*value)), 12) % 1, support)
                    for key, value, support in rows]
        mass = defaultdict(float)
        for _key, value, support in rows:
            mass[value] += support
        ordered = sorted(mass)
        total = sum(mass.values())
        ranks, before = {}, 0.
        for value in ordered:
            ranks[value] = (before+mass[value]/2)/total
            before += mass[value]
        if name != 'tempo' and len(ordered) > 1:
            low, high = ranks[ordered[0]], ranks[ordered[-1]]
            ranks = {value: (rank-low)/(high-low) for value, rank in ranks.items()}
        for key, value, support in rows:
            result[key][name] = (ranks[value], support)
    return result


def _circular_dispersion(values, supported):
    """Exact O(M) circular expected distance 2*min(|x-y|, 1-|x-y|) on sorted [0, 1) values."""
    size = len(values)
    pw = np.empty(size + 1)
    pw[0] = 0.
    np.cumsum(supported, out=pw[1:])
    pwx = np.empty(size + 1)
    pwx[0] = 0.
    np.cumsum(values * supported, out=pwx[1:])
    split = np.searchsorted(values, values + .5, side='right')
    after = np.arange(size) + 1
    w_near = pw[split] - pw[after]
    wx_near = pwx[split] - pwx[after]
    w_far = pw[-1] - pw[split]
    wx_far = pwx[-1] - pwx[split]
    total = np.sum(supported * ((wx_near - values * w_near) + ((1. + values) * w_far - wx_far)))
    return float(4. * total)


def _maximum_circular_distance(values):
    """Exact O(N log N) maximum expected circular distance over sorted unique [0, 1) values.

    For sorted points x_0 < ... < x_{n-1} on S^1, the KKT condition D p = lambda*1
    maps under the cyclic second-difference operator L to the sparse antipodal
    interpolation Markov chain (I - P) p = 0 with at most 2 off-diagonal entries
    per column. When any exact antipodal pair exists, half-mass on that pair
    attains the global circle supremum 0.5; otherwise P has a unique stationary
    distribution p >= 0 that satisfies D p = lambda*1 everywhere.
    """
    from scipy.sparse import csc_matrix, csr_matrix
    from scipy.sparse.linalg import spsolve

    size = len(values)
    if size < 2:
        return 0.
    nxt = np.empty(size)
    nxt[:-1] = values[1:]
    nxt[-1] = values[0] + 1.
    gaps = nxt - values
    antipodes = (values + .5) % 1.
    left = (np.searchsorted(values, antipodes, side='right') - 1) % size
    right = (left + 1) % size
    offset = (antipodes - values[left]) % 1.
    if np.any((offset <= 1e-12) | ((gaps[left] - offset) <= 1e-12)):
        return .5
    theta = offset / gaps[left]
    indices = np.arange(size)
    rows = np.concatenate([indices, left, right])
    cols = np.concatenate([indices, indices, indices])
    data = np.concatenate([np.ones(size), -(1. - theta), -theta])
    system = csr_matrix((data, (rows, cols)), shape=(size, size)).tolil()
    system[0, :] = 1.
    rhs = np.zeros(size)
    rhs[0] = 1.
    weights = spsolve(csc_matrix(system), rhs)
    weights = np.maximum(weights, 0.)
    weights /= weights.sum()
    return _circular_dispersion(values, weights)


def _maximum_distance(distance):
    """Maximize expected distance over curated style-family distributions.

    Curated family distances need not be concave, so start from every family
    rather than assuming equal shares maximize spread.
    """
    from scipy.optimize import minimize

    size = len(distance)
    if size < 2:
        return 0.
    starts = [np.full(size, 1/size), *np.eye(size)]
    best = 0.
    for start in starts:
        fit = minimize(lambda p: -float(p@distance@p), start,
                       jac=lambda p: -2*distance@p, bounds=[(0., 1.)]*size,
                       constraints={'type': 'eq', 'fun': lambda p: p.sum()-1,
                                    'jac': lambda p: np.ones(size)},
                       method='SLSQP', options={'ftol': 1e-12, 'maxiter': 200})
        if not fit.success:
            raise ArithmeticError(f'Cannot normalize musical spread: {fit.message}')
        best = max(best, -float(fit.fun))
    return best


def _scales(genres, reference):
    families = {genre_map.family(genre_map.subgenre(genre)) for genre in set(genres.values())
                if genre_map.subgenre(genre)}
    families = sorted(family for family in families if family and not family.startswith('other:'))
    distance = np.array([[genre_map.family_distance(a, b) for a in families] for b in families])
    scales = {'style': _maximum_distance(distance)}
    for name in {name for values in reference.values() for name in values}:
        values = np.unique([row[name][0] for row in reference.values() if name in row])
        if name == 'tempo':
            scales[name] = _maximum_circular_distance(values)
        else:
            # Linear ranks include both endpoints, attained with half the mass
            # on each. An invariant measurement has no spread.
            scales[name] = float(values[-1]-values[0])/2 if len(values) else 0.
    return scales


def _component(weights, features, name, scale):
    rows = [(values[name][0], weights[key], values[name][1])
            for key, values in features.items() if key in weights and name in values]
    if not rows:
        return None, 0.
    p = np.array([weight for _value, weight, _support in rows])
    covered = max(0., float(p.sum()**2-p@p))
    if covered == 0 and len(weights) > 1:
        return None, 0.
    ordered = sorted((value, weight*support) for value, weight, support in rows)
    values, supported = np.array(ordered).T
    supported /= supported.sum()
    if name == 'tempo':
        distance = _circular_dispersion(values, supported)
    else:
        # E|X-Y| from sorted cumulative mass, including zero self-distance.
        before = np.cumsum(supported)-supported
        weighted = np.cumsum(values*supported)-values*supported
        distance = float(2*np.sum(supported*(values*before-weighted)))
    return min(100., max(0., 100*distance/scale)) if scale else 0., covered


def _axis(weights, features, names, scales):
    readings = [_component(weights, features, name, scales.get(name, 0.)) for name in names]
    available = [(value, covered) for value, covered in readings if value is not None]
    known = sum(any(name in features.get(key, {}) for name in names) for key in weights)
    total = sum(covered for _value, covered in available)
    if not available:
        return None, 0., known
    value = sum(value*covered for value, covered in available)/total if total else 0.
    return min(100., max(0., value)), max(covered for _value, covered in available), known


def _style(weights, genres, scale):
    mass, squares, count = defaultdict(float), defaultdict(float), 0
    for key, weight in weights.items():
        genre = genre_map.subgenre(genres.get(key))
        family = genre_map.family(genre)
        if genre and family and not family.startswith('other:'):
            mass[family] += weight
            squares[family] += weight*weight
            count += 1
    known_pairs = sum(mass.values())**2-sum(squares.values())
    distance = sum(a*b*genre_map.family_distance(left, right)
                   for left, a in mass.items() for right, b in mass.items())
    observed = sum(mass.values())**2
    value = None
    if count and (len(weights) == 1 or known_pairs > 0):
        value = min(100., 100*distance/observed/scale) if scale else 0.
    return value, max(0., known_pairs), count


def fingerprint(weights, genres, features):
    reference = _reference(features)
    return _fingerprint(weights, genres, reference, _scales(genres, reference))


def _fingerprint(weights, genres, reference, scales):
    weights = normalized(weights)
    distinct = max(0., 1-sum(p*p for p in weights.values()))
    axes = []
    for key, label, names in AXES:
        value, covered, known = (_axis(weights, reference, names, scales) if names
                                 else _style(weights, genres, scales['style']))
        coverage = min(1., covered/distinct) if distinct > 0 else float(bool(known))
        axes.append({'key': key, 'label': label, 'value': value, 'known': known,
                     'coverage': coverage})
    available = [axis for axis in axes if axis['value'] is not None]
    # Genre alone cannot establish the requested beyond-genre reading.
    usable = bool(weights and any(axis['key'] != 'style' for axis in available))
    total = sum(axis['coverage'] for axis in available)
    score = (min(100., max(0., sum(axis['value']*axis['coverage'] for axis in available)/total))
             if usable and total else None)
    coverage = sum(axis['coverage'] for axis in axes)/len(axes) if weights else 0.
    return {'score': score, 'axes': axes, 'recordings': len(weights), 'coverage': coverage,
            'estimated': bool(score is not None and coverage < 1-1e-9)}


def calculate(likes, listening, genres, profiles, *, evidence=None):
    features = {}
    for idx, (key, profile) in enumerate(profiles.items()):
        if idx and idx % 512 == 0:
            time.sleep(0)
        features[key] = sound(profile)
    reference = _reference(features)
    scales = _scales(genres, reference)
    combined = interests(likes, listening)
    layers = {name: _fingerprint(weights, genres, reference, scales) for name, weights in (
        ('combined', combined), ('likes', dict.fromkeys(likes, 1.)), ('listening', listening))}
    return {'score': layers['combined']['score'], 'estimated': layers['combined']['estimated'],
            'layers': layers, 'likes': len(set(likes)), 'listening': evidence or {},
            'sound_recordings': sum(bool(features.get(key)) for key in combined),
            'recordings': len(combined)}
