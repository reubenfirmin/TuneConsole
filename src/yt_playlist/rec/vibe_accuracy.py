"""Compare the last two pre-audio predictions with the same first audio score."""
from collections import defaultdict, OrderedDict
import copy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import os
import threading

from yt_playlist.core.activity import check_stopping
from yt_playlist.rec.vibe_presets import PRESETS

log = logging.getLogger(__name__)
ERROR_BANDS = ((0, 5), (5, 10), (10, 20), (20, 30), (30, 50), (50, 101))


@dataclass
class Preparation:
    revision: object = None
    pending: bool = False


def _check(row):
    recording, actual, first_at, earlier, prediction, forecasts = row
    if prediction is None:
        return None
    result = {'at': first_at, 'prediction': prediction, 'measured': actual,
              'error': 100 * abs(prediction - actual)}
    if earlier is not None:
        result.update(earlier=earlier, earlier_error=100 * abs(earlier - actual))
    return result


def prepare(store, previous=None):
    """Persist completed comparisons; reading the report never queries the catalog."""
    state = previous if previous is not None else Preparation()
    revision = store.vibe_predictions.repository.accuracy_revision()
    if revision is not None and revision == state.revision:
        return state
    model = store.vibe_models
    for vibe in PRESETS:
        check_stopping()
        report = model.accuracy.read(vibe)
        with store.read_view(pinned=True, seconds=10) as reader:
            rows = reader.vibe_predictions.repository.accuracy_observations(vibe)
        # These are successive saved predictions, regardless of model identity.
        # Keep completed comparisons when prediction retention removes a row.
        checks = dict(report.get('prediction_checks', {}))
        eligible = {key: {'at': row['at']} for key, row in report.get('prediction_eligible', {}).items()}
        for row in rows:
            key = str(row[0])
            eligible[key] = {'at': row[2]}
            result = _check(row)
            prior = checks.get(key, {})
            if result is not None and ('earlier' in result or 'earlier' not in prior):
                checks[key] = result
        for key, check in checks.items():
            eligible[key] = {'at': check['at']}
        updated = {'prediction_checks': checks, 'prediction_eligible': eligible}
        if updated != report and not model.accuracy.replace(vibe, report, updated):
            state.revision = None
            state.pending = True
            return state
    state.revision = revision
    state.pending = False
    return state


def _band(value):
    value = round(value, 10)  # Do not put a floating-point 9.999999999999998 in the 5–10 bin.
    return next(index for index, (low, high) in enumerate(ERROR_BANDS) if low <= value < high)


def _period(at, unit):
    day = datetime.fromtimestamp(at, timezone.utc).date()
    return (day - timedelta(days=day.weekday()) if unit == 'week' else day.replace(day=1)).isoformat()


def _label(period, unit):
    start = datetime.fromisoformat(period)
    if unit == 'month':
        return start.strftime('%b %Y')
    end = start + timedelta(days=6)
    return start.strftime('%b %d') + '–' + (end.strftime('%d') if start.month == end.month else end.strftime('%b %d'))


def _periods(checks, eligible, unit):
    periods = defaultdict(lambda: {'eligible': 0, 'missing': 0, 'single': 0, 'count': 0,
                                   'error_totals': [0., 0.],
                                   'errors': [[0] * len(ERROR_BANDS) for _ in range(2)]})
    for key, observation in eligible.items():
        row = periods[_period(observation['at'], unit)]
        row['eligible'] += 1
        if key not in checks:
            row['missing'] += 1
        elif 'earlier' not in checks[key]:
            row['single'] += 1
    for check in checks.values():
        if 'earlier' not in check:
            continue
        row = periods[_period(check['at'], unit)]
        row['count'] += 1
        for index, error in enumerate((check['earlier_error'], check['error'])):
            row['error_totals'][index] += error
            row['errors'][index][_band(error)] += 1
    return [{'date': period, 'label': _label(period, unit), **row,
             'mean_errors': [round(total / row['count'], 1) for total in row['error_totals']]
                            if row['count'] else []}
            for period, row in sorted(periods.items(), reverse=True)]


def _offset(period, start, unit):
    if unit == 'week':
        return (period - start).days // 7
    return (period.year - start.year) * 12 + period.month - start.month


_HISTORY_LOCK = threading.Lock()
_HISTORY_CACHE: OrderedDict[tuple, dict] = OrderedDict()
_HISTORY_CACHE_MAX = 24


def _file_stamp(files, vibe):
    path_fn = getattr(files, '_path', None)
    if not callable(path_fn):
        return None
    try:
        st = os.stat(path_fn(vibe))
        return (st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return ('missing',)
    except OSError:
        return None


def history(files, vibe=None):
    vibe = vibe if vibe in PRESETS else next(iter(PRESETS))
    stamp = _file_stamp(files, vibe)
    cache_key = (id(files), vibe, stamp) if stamp is not None else None
    if cache_key is not None:
        with _HISTORY_LOCK:
            cached = _HISTORY_CACHE.get(cache_key)
            if cached is not None:
                _HISTORY_CACHE.move_to_end(cache_key)
                return copy.deepcopy(cached)
    try:
        report = files.read(vibe)
    except (OSError, ValueError):
        log.warning('Unable to read retained Vibe evaluation for %s', vibe, exc_info=True)
        report = {}
    checks = report.get('prediction_checks', {})
    eligible = {**report.get('prediction_eligible', {}),
                **{key: {'at': check['at']} for key, check in checks.items()}}
    dates = [datetime.fromtimestamp(row['at'], timezone.utc).date() for row in eligible.values()]
    unit = 'week' if dates and (max(dates) - min(dates)).days <= 84 else 'month'
    periods = _periods(checks, eligible, unit)
    coverage_start = datetime.fromisoformat(periods[-1]['date']) if periods else None
    for period in periods:
        period['offset'] = _offset(datetime.fromisoformat(period['date']), coverage_start, unit)
    result = {'key': vibe, 'label': PRESETS[vibe]['label'], 'periods': periods, 'unit': unit,
              'total': sum(row['count'] for row in periods), 'eligible_total': len(eligible),
              'coverage_max': max((row['eligible'] for row in periods), default=1),
              'coverage_span': periods[0]['offset'] + 1 if periods else 1,
              'bands': ['0–5', '5–10', '10–20', '20–30', '30–50', '50+'],
              }
    if cache_key is not None:
        with _HISTORY_LOCK:
            _HISTORY_CACHE[cache_key] = copy.deepcopy(result)
            _HISTORY_CACHE.move_to_end(cache_key)
            while len(_HISTORY_CACHE) > _HISTORY_CACHE_MAX:
                _HISTORY_CACHE.popitem(last=False)
    return result
