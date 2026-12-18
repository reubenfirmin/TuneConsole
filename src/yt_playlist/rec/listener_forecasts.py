"""Chronological response forecasts. Training belongs to the listening worker."""
from collections import defaultdict
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from itertools import groupby

import numpy as np

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.listening_calendar import zone
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE
from yt_playlist.rec import forecast_inputs, listener_appetite, listener_calibration, listener_fatigue
from yt_playlist.rec.listener_calibration import OUTCOMES, RETURN_DAYS


PARAMETERS = ('forecast_penalty', 'forecast_scale_floor', 'now_window_h',
              *listener_appetite.PARAMETERS, *listener_fatigue.PARAMETERS)


def _accumulate_response(stats, name, x, hit, day, origin):
    """Sufficient statistics for centered ridge. Save no historical design matrix."""
    if name not in stats:
        stats[name] = dict(count=0, hits=0, days=0, sources={}, sums=np.zeros_like(x),
                           cross=np.zeros_like(x), gram=np.zeros((len(x), len(x))))
    s = stats[name]
    s['count'] += 1
    s['hits'] += hit
    if s.get('last_day') != day:
        s['days'] += 1
        s['last_day'] = day
    source = s['sources'].setdefault(origin, dict(days=0))
    if source.get('last_day') != day:
        source['days'] += 1
        source['last_day'] = day
    s['sums'] += x
    s['gram'] += np.outer(x, x)
    if hit:
        s['cross'] += x


def _response_fit(s, params):
    """Standardize on training rows only. Leave the intercept unpenalized."""
    n, hits = s.get('count', 0), s.get('hits', 0)
    rate = listener_calibration.estimate(hits, n, s.get('days', 0), params)
    if hits in (0, n):
        return rate, dict(intercept=rate['baseline'], coefficients=[], fallback=rate['fallback'])
    mean = s['sums'] / n
    gram = s['gram'] - np.outer(s['sums'], mean)
    scale = np.sqrt(np.maximum(params['forecast_scale_floor'] ** 2, np.diag(gram) / n))
    # In original feature units the diagonal penalty is lambda * scale^2.
    gram.flat[::len(mean) + 1] += params['forecast_penalty'] * scale ** 2
    beta = np.linalg.solve(gram, s['cross'] - mean * hits)
    # A single exit on one playlist cannot borrow the apparent precision of
    # hundreds of measured completions on generated lists.
    coverage = {origin: source['days'] / (source['days'] + params['calibration_confidence_days'])
                for origin, source in s['sources'].items()}
    return rate, dict(intercept=float(hits / n - mean @ beta), coefficients=beta.tolist(),
                      source_coverage=coverage, fallback=None)


def _fit_responses(stats, params):
    rates, models = {}, {}
    for name in OUTCOMES:
        rates[name], models[name] = _response_fit(stats.get(name, {}), params)
    return rates, models


def _probabilities(vector, rates, models, origin):
    result = {}
    for name in OUTCOMES:
        model, rate = models.get(name), rates[name]
        fitted = model and model['coefficients']
        baseline = rate['baseline']
        reliability = model['source_coverage'].get(origin, 0.) if fitted else 0.
        value = model['intercept'] + np.dot(vector, model['coefficients']) if fitted else baseline
        bounded = max(0., min(1., float(value)))
        fallback = model['fallback'] if model else 'unobserved'
        if fitted and not reliability:
            fallback = 'unobserved source'
        result[name] = dict(probability=baseline + reliability * (bounded - baseline), baseline=baseline,
                            reliability=reliability, fallback=fallback)
    return result


def _local_cut(row, days=0):
    day = date.fromisoformat(row['day']) + timedelta(days=days)
    return datetime.combine(day, time.min, zone(row['timezone'])).timestamp()


def _rating_stats(state, stats, cut):
    """Fold settled dates once. Only still-reversible dates need a temporary fit."""
    pending = state.setdefault('rating_days', {})
    unresolved = []
    for day, rows in list(pending.items()):
        if any(r['settled'] > cut for r in rows):
            unresolved.append((day, rows))
        else:
            _count_ratings(stats, day, rows, cut)
            del pending[day]
    if not unresolved:
        return stats
    current = {**stats, **{k: deepcopy(stats[k]) for k in ('like', 'skull') if k in stats}}
    for day, rows in unresolved:
        _count_ratings(current, day, rows, cut)
    return current


def _count_ratings(stats, day, rows, cut):
    seen = set()
    for row in rows:
        if row['key'] in seen or row['ready'] > cut:
            continue
        status = next((value for at, until, value in reversed(row['changes'])
                       if at <= cut and (until is None or cut < until)), None)
        if not status and not row['covered'] and cut >= row['covered_until']:
            continue
        seen.add(row['key'])
        for name, value in (('like', 'LIKE'), ('skull', 'DISLIKE')):
            _accumulate_response(stats, name, np.asarray(row['vector'], dtype=float),
                                 int(status == value), day, row['origin'])


def _admit_resolved(state, stats, cut, params):
    waiting = []
    for item in state.get('waiting', ()):
        row = item.get('row')
        if row and item['ready'] <= cut:
            forecast_inputs.admit_prior(state, item.pop('row'), params)
        for name, hit in list(item['labels'].items()):
            available = item['mature'] if name == 'return' else item['ready']
            if available <= cut:
                _accumulate_response(stats, name, np.asarray(item['vector'], dtype=float), hit,
                                     item['day'], item['origin'])
                del item['labels'][name]
        if 'row' in item or item['labels']:
            waiting.append(item)
    state['waiting'] = waiting
    forecast_inputs.resolve_marks(state, cut, params)
    return _rating_stats(state, stats, cut)


def _walk_dates(state, rows, params, receipts, *, through=None):
    """Forecast a whole local date before allowing any of its outcomes to train."""
    stats = state.setdefault('stats', {})
    for s in stats.values():
        for field in ('sums', 'cross', 'gram'):
            s[field] = np.asarray(s[field], dtype=float)
    for cut, batch in groupby(sorted(rows, key=_local_cut), _local_cut):
        check_cancellable_work()
        rates, models = _fit_responses(_admit_resolved(state, stats, cut, params), params)
        describe = None
        for row in batch:
            if describe is None:
                describe = forecast_inputs.historical_inputs(state, row['account'], row['day'], cut, rates, params)
            vector = describe(row)
            identity = str(row['id'])
            receipt = receipts.get(identity)
            if not receipt or (receipt['at'], receipt['key']) != (row['at'], row['key']):
                receipt = dict(key=row['key'], at=row['at'], day=row['day'], origin=row['origin'],
                               predictions=_probabilities(vector, rates, models, row['origin']))
            receipts[identity] = dict(receipt, actual=row['labels'])
            changes = row['rating_changes']
            if changes or row['covered'] or row['covered_until'] > cut:
                settled = max(row['known_at'], row['covered_until'], *(end or at for at, end, _ in changes))
                state['rating_days'].setdefault(row['day'], []).append(dict(
                    key=row['key'], origin=row['origin'], vector=vector, ready=row['known_at'], settled=settled,
                    changes=changes, covered=row['covered'], covered_until=row['covered_until']))
            state['waiting'].append(dict(day=row['day'], origin=row['origin'], vector=vector, row=row,
                                         labels={k: v for k, v in row['labels'].items() if k not in ('like', 'skull')},
                                         ready=row['known_at'],
                                         mature=_local_cut(row, RETURN_DAYS + 1)))
    if through is not None:
        return _fit_responses(_admit_resolved(state, stats, through, params), params)[1]
    for s in stats.values():
        for field in ('sums', 'cross', 'gram'):
            s[field] = s[field].tolist()


def _forecast_errors(receipts):
    """Give dates equal weight. Missing labels enter neither loss nor denominator."""
    reports = {}
    for name in OUTCOMES:
        dates, sources = {}, {}
        for receipt in receipts.values():
            source = sources.setdefault(receipt['origin'], dict(starts=0, measured=0))
            source['starts'] += 1
            if name not in receipt['actual']:
                continue
            source['measured'] += 1
            day = dates.setdefault(receipt['day'], dict(count=0, error=0., baseline_error=0.))
            day['count'] += 1
            prediction, hit = receipt['predictions'][name], receipt['actual'][name]
            day['error'] += (prediction['probability'] - hit) ** 2
            day['baseline_error'] += (prediction['baseline'] - hit) ** 2
        summary = reports[name] = dict(dates=dates, sources=sources)
        for metric in ('error', 'baseline_error'):
            for day in dates.values():
                day[metric] /= day['count']
            summary[metric] = sum(day[metric] for day in dates.values()) / len(dates) if dates else None
    return reports


def fold_forecasts(trials, inputs, archive, previous, *, through=None):
    """Checkpoint only the dates closed by calibration. Replace the open tail on refresh."""
    params = {**inputs[3], **inputs[5], **inputs[6]}
    closed, tail = defaultdict(list), defaultdict(list)
    for row in trials:
        (closed if row['closed'] else tail)[str(row['account'])].append(row)
    listeners = {}
    for owner in sorted(archive.keys() | closed.keys() | tail.keys()):
        state = archive.setdefault(owner, {})
        receipts = state.pop('receipts', {})
        prior = previous.get('listeners', {}).get(owner, {}).get('receipts', {})
        for key in state.pop('archived_ids', ()):
            receipts[key] = prior[key]
        for row in closed[owner]:
            key = str(row['id'])
            if key in prior:
                receipts[key] = prior[key]
        if closed[owner]:
            _walk_dates(state, closed[owner], params, receipts)
        if through is None:
            state['receipts'] = receipts
            continue
        state['archived_ids'] = list(receipts)
        for row in tail[owner]:
            key = str(row['id'])
            if key in prior:
                receipts[key] = prior[key]
        models = _walk_dates(deepcopy(state), tail[owner], params, receipts, through=through)
        listeners[owner] = dict(models=models, receipts=receipts, evaluation=_forecast_errors(receipts))
    return dict(through=through, archive=archive, listeners=listeners)


def response_forecasts(store, account, now, *, playlist=None, publication=None, dimensions=None):
    """Return a batch scorer. Calls for individual candidates never read history or fit."""
    document = publication if publication is not None else store.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
    publication = document.get('response_forecasts', {})
    through = document.get('current', {}).get('through')
    prepared = None
    if through is not None and publication.get('through') == through <= now:
        prepared = publication['listeners'].get(str(account))
    rates = listener_calibration.for_listener(store, account, now, publication=document)
    if not prepared:
        return lambda key, artist, release, origin: _probabilities([], rates, {}, origin)
    describe = forecast_inputs.candidate_inputs(store, account, now, document, playlist=playlist,
                                               dimensions=dimensions)

    def score(key, artist, release, origin):
        return _probabilities(describe(key, artist, release, origin), rates, prepared['models'], origin)
    return score
