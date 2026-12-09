"""One dated chart of completed first checks and identifiable repeat runs."""

import math
from bisect import bisect_right
from datetime import datetime


COLORS = tuple(f'var(--enrich-series-{index})' for index in range(1, 7))
ALL_COLOR = 'var(--enrich-series-all)'


def run_colors(runs):
    return {run['id']: COLORS[index % len(COLORS)] for index, run in enumerate(runs) if 'id' in run}


def history_chart(timeline, runs, total):
    """Keep all history together, with space for small and short repeat runs.

    Counts use log(1 + count), including a real zero. Time retains chronological
    order and every date: half the width follows elapsed time, half is shared
    between recorded run boundaries. Interpolation within each interval stays
    linear. This expands short runs without a date cutoff or an isolated view.
    Both non-linear scales are labeled in the plot; readouts retain exact facts.
    """
    def date(at):
        return datetime.fromtimestamp(at).strftime('%b %-d, %Y · %H:%M')

    series = [{'label': 'First checks', 'count': timeline[-1]['n'] if timeline else 0,
               'started': date(timeline[0]['t']) if timeline else '',
               'finished': date(timeline[-1]['t']) if timeline else '',
               'color': ALL_COLOR, 'points': timeline, 'first': True}]
    series += [{**run, 'label': ('Earlier checks' if run.get('id') == 'retained-repeat-checks'
                              else date(run['started_at'])),
                'started': date(run['started_at']), 'finished': date(run['finished_at']),
                'color': COLORS[index % len(COLORS)], 'first': False}
               for index, run in enumerate(runs)]
    series = [item for item in series if item['count'] and item['points']]
    recorded_runs = [item for item in series if not item['first']
                     and item.get('id') != 'retained-repeat-checks']
    latest = max(recorded_runs, key=lambda item: item['finished_at'], default=None)
    maximum = max(total, *(item['count'] for item in series), 1)
    unit = 10 ** math.floor(math.log10(maximum))
    ceiling = next(factor * unit for factor in (1, 2, 5, 10) if factor * unit >= maximum)
    counts = [0, *(10 ** power for power in range(math.ceil(math.log10(ceiling))))]
    counts.append(ceiling)
    times = [point['t'] for item in series for point in item['points']]
    lo, hi = (min(times), max(times)) if times else (0, 0)
    anchors = sorted({lo, hi, *(point['t'] for item in recorded_runs
                               for point in (item['points'][0], item['points'][-1]))})
    positions = [((at - lo) / (hi - lo) + index / (len(anchors) - 1)) / 2
                 for index, at in enumerate(anchors)] if hi > lo else [.5]
    top, height = 100, 300
    bottom, right = top + height, 1136

    def interpolate(value, source, target):
        if len(source) == 1:
            return target[0]
        index = min(max(0, bisect_right(source, value) - 1), len(source) - 2)
        fraction = (value - source[index]) / (source[index + 1] - source[index])
        return target[index] + fraction * (target[index + 1] - target[index])

    def x(at):
        return 72 + (right - 72) * (.03 + .94 * interpolate(at, anchors, positions))

    def y(count):
        return bottom - height * math.log1p(count) / math.log1p(ceiling)

    for item in series:
        points = [(round(x(point['t']), 2), round(y(point['n']), 2))
                  for point in item['points']]
        item['path'] = ' '.join(f'{"M" if index == 0 else "L"}{px},{py}'
                                for index, (px, py) in enumerate(points))
        item['x'], item['y'] = points[-1]
    span = hi - lo
    time_format = '%H:%M:%S' if span < 600 else '%H:%M'
    ticks = [lo] if hi == lo else [interpolate(index / 4, positions, anchors) for index in range(5)]
    tick_dates = [datetime.fromtimestamp(at).strftime('%b %-d, %Y') for at in ticks]
    show_time = span < 2 * 86400 or len(set(tick_dates)) < len(tick_dates)
    latest_series = next((index for index, item in enumerate(series) if item is latest), 0)
    return {
        'chart_series': series, 'runs': runs, 'run_total': len(recorded_runs),
        'latest_series': latest_series, 'selected_series': latest_series,
        'latest_run_id': latest.get('id') if latest else None,
        'chart_height': bottom + 100, 'chart_bottom': bottom,
        'run_ticks': [{'count': count, 'y': round(y(count), 2)} for count in counts],
        'time_ticks': [{'x': round(x(at), 2),
                        'label': datetime.fromtimestamp(at).strftime('%b %-d, %Y'),
                        'time': datetime.fromtimestamp(at).strftime(time_format) if show_time else ''}
                       for at in ticks],
        'latest_run_count': latest['count'] if latest else 0,
    }
