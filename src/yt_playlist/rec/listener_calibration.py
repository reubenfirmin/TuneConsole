"""Personal response rates from the listening worker's admitted observations."""
from bisect import bisect_right
from collections import defaultdict
from copy import deepcopy
from datetime import date

from yt_playlist.core.listening_calendar import day_at
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE, SESSION_IDLE_S
from yt_playlist.rec import rec_params


OUTCOMES = ('complete', 'early', 'late', 'like', 'skull', 'pause', 'return')
PARAMETERS = ('calibration_smoothing', 'calibration_confidence_days')
RETURN_DAYS = 7


def play_signal(response):
    """Give a measured start one interpretation for both listener estimates."""
    values = response['values']
    if values.get('early'):
        return 'early', -1
    if values.get('late'):
        return 'late', -1
    if values.get('complete'):
        return 'complete', 1
    if not response['generated'] and 'complete' not in values:
        return 'play', 1
    return None


def response_strength(rates, source, amount):
    """Discount habitual responses in proportion to observed coverage."""
    rate = rates.get(source)
    return amount * (1 - rate['baseline'] * rate['coverage']) if rate else amount


def personal_rate(hits, count, smoothing):
    """Symmetric beta prior used by the chronological calibration replay."""
    return (hits + smoothing / 2) / (count + smoothing)


def estimate(hits, count, days, settings, *, layers=None):
    base = personal_rate(hits, count, settings['calibration_smoothing'])
    coverage = days / (days + settings['calibration_confidence_days'])
    agreement = abs(2 * hits - count) / count if count else 0.
    # Confidence in a direction and precision of the usual rate are different.
    # A stable 50/50 rate is informative but supplies no directional preference.
    reason = ('unobserved' if not count else 'one-sided' if hits in (0, count)
              else 'sparse' if days < settings['calibration_confidence_days']
              else 'balanced' if not agreement else None)
    counts = dict(now=0, today=0, recent=0)
    counts.update(layers or {})
    counts['permanent'] = count - sum(counts.values())
    return dict(baseline=base, hits=hits, count=count, days=days, coverage=coverage, layers=counts,
                confidence=coverage * agreement, fallback=reason)


def for_listener(store, account, now, *, publication=None):
    """Read one prepared account. Never project a later snapshot into an earlier decision."""
    if publication is None:
        publication = store.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
    model = publication.get('calibration', {})
    if model and model['through'] <= now:
        rates = model['listeners'].get(str(account))
        if rates:
            return rates
    settings = rec_params.get_params(store, PARAMETERS)
    return {name: estimate(0, 0, 0, settings) for name in OUTCOMES}


def _votes(rows, ratings, coverage, now, trials):
    """First measured outcome per recording, listener and local date, independently by response."""
    dates, starts = defaultdict(list), defaultdict(list)
    marks, today = {}, {}
    changes = defaultdict(list)
    temporary = defaultdict(list)
    for i, row in enumerate(rows):
        account, key = str(row['account']), row['key']
        starts[account].append((row['at'], i))
        dates[account, key].append(date.fromisoformat(row['day']).toordinal())
        if row['next']:
            coverage.setdefault(account, {}).setdefault('next', row['at'])
    for days in dates.values():
        days.sort()
    for action in ratings:
        account, at = str(action['account_id']), action['played_at']
        if at > now:
            continue
        until = action.get('superseded_at')
        if until is None:
            coverage.setdefault(account, {}).setdefault('rating', at)
        else:
            temporary[account].append((at, until))
        candidates = starts[account]
        index = bisect_right(candidates, (at, len(rows))) - 1
        if index >= 0:
            start, i = candidates[index]
            if at - start <= SESSION_IDLE_S and rows[i]['key'] == action['identity_key']:
                if until is None:
                    marks[i] = action
                changes[i].append((at, until, action['status']))
    # A later withdrawal can also end the only evidence that rating
    # telemetry existed. Keep this coverage separate from current calibration.
    for periods in temporary.values():
        periods.reverse()
    expires = {account: times['rating_until'] for account, times in coverage.items() if 'rating_until' in times}
    seen = set()
    for i, row in enumerate(rows):
        account, key, day = str(row['account']), row['key'], row['day']
        values = row['values'].copy()
        available = coverage.get(account, {})
        if row['at'] < available.get('next', float('inf')):
            values.pop('late', None)
        mark = marks.get(i, {})
        covered = 'complete' in values and row['at'] >= available.get('rating', float('inf'))
        if mark or covered:
            values.update(like=mark.get('status') == 'LIKE', skull=mark.get('status') == 'DISLIKE')
        ordinal = date.fromisoformat(day).toordinal()
        end = ordinal + RETURN_DAYS
        # The experiment measures another listening date, not a deliberate
        # request. Same-day replays never count as a seven-day return.
        zone = row['timezone']
        if zone not in today:
            today[zone] = date.fromisoformat(day_at(now, zone)).toordinal()
        if today[zone] > end:
            days = dates[account, key]
            following = bisect_right(days, ordinal)
            values['return'] = following < len(days) and days[following] <= end
        labels = {}
        for outcome, value in values.items():
            identity = account, key, day, outcome
            if identity not in seen:
                seen.add(identity)
                labels[outcome] = int(value)
                yield row, outcome, int(value)
        if trials is not None:
            periods = temporary[account]
            while periods and periods[-1][0] <= row['at']:
                _, until = periods.pop()
                expires[account] = max(expires.get(account, 0), until)
            # Replay applies its own daily limit after resolving the mark at
            # each cutoff. A later replay can still change a direct preference.
            trials.append(dict(row, labels=labels, rating_changes=changes[i], covered=covered,
                               covered_until=expires.get(account, 0) if 'complete' in values and not covered else 0))


def _add(counts, account, outcome, day, hit):
    state = counts.setdefault(account, {}).setdefault(outcome, [0, 0, 0, None])
    state[0] += hit
    state[1] += 1
    if state[3] != day:
        state[2] += 1
        state[3] = day


def _fold(now, since, responses, ratings, history, *, window=None, trials=None):
    """A replay page needs only counts and the dates still open for returns."""
    history = history or {}
    rows = sorted((r for r in [*history.get('pending', ()), *responses] if r['at'] <= now),
                  key=lambda r: r['at'])
    actions = sorted([*history.get('ratings', ()), *ratings], key=lambda r: r['played_at'])
    coverage = deepcopy(history.get('coverage', {}))
    prior = deepcopy(history.get('counts', {}))
    total = deepcopy(prior)
    layers = {}
    # Close whole local dates only. A page or the moving window can split a
    # recording day, and a later correction can still affect its return label.
    boundary = date.fromisoformat(day_at(since, 'UTC')).toordinal() - RETURN_DAYS - 1

    def closed(row):
        return date.fromisoformat(row['day']).toordinal() < boundary

    for row, outcome, hit in sorted(_votes(rows, actions, coverage, now, trials), key=lambda v: v[0]['day']):
        account, day = str(row['account']), row['day']
        if window:
            _add(total, account, outcome, day, hit)
        if closed(row):
            _add(prior, account, outcome, day, hit)
        elif window and row['at'] >= since:
            stage = window.stage(row['at'], row['account'])
            counts = layers.setdefault(account, {}).setdefault(outcome, {})
            counts[stage] = counts.get(stage, 0) + 1

    # The live window is replaced on refresh. Do not let a retracted mark
    # leave a spurious observation channel behind in the historical state.
    pending = [r for r in rows if r['at'] < since and not closed(r)]
    first = min((r['at'] for r in pending), default=since)
    archived = {a: {k: t for k, t in times.items() if (t > first if k == 'rating_until' else t < since)}
                for a, times in coverage.items()}
    for action in actions:
        until = action.get('superseded_at')
        if until is not None and action['played_at'] < first < until:
            prior_coverage = archived.setdefault(str(action['account_id']), {})
            prior_coverage['rating_until'] = max(prior_coverage.get('rating_until', 0), until)
    saved = dict(counts=prior, pending=pending, coverage=archived,
                 ratings=[a for a in actions if first <= a['played_at'] < since])
    if trials is not None:
        for trial in trials:
            trial['closed'] = closed(trial)
    return saved, total, layers, coverage


def checkpoint(work, through, *, trials=None):
    """Consume only the interleaved plays and marks actually visited on this page."""
    from math import nextafter

    if not work['older_responses'] and not work['older_ratings']:
        return
    # A second page may have more rows at exactly the same timestamp.
    since = min(work['since'], nextafter(through, float('inf')))
    work['calibration_history'], _, _, _ = _fold(work['until'], since, work['older_responses'],
                                                  work['older_ratings'], work.get('calibration_history'), trials=trials)
    work['older_responses'].clear()
    work['older_ratings'].clear()


def prepare(window, since, responses, ratings, settings, *, history=None, trials=None):
    """Combine the archived counts and the current pipeline without rereading playback."""
    saved, total, layers, coverage = _fold(window.now, since, responses, ratings, history, window=window, trials=trials)
    listeners = {}
    for account, outcomes in total.items():
        rates = listeners[account] = {}
        for outcome in OUTCOMES:
            hits, count, days, _ = outcomes.get(outcome, (0, 0, 0, None))
            rates[outcome] = estimate(hits, count, days, settings, layers=layers.get(account, {}).get(outcome))
        # Subject rates must not treat an earlier completion as a measured
        # absence of late Next before this listener had Next telemetry.
        rates['late']['observed_from'] = coverage.get(account, {}).get('next')
    return dict(through=window.now, listeners=listeners, history=saved)
