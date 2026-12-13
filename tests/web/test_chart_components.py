from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from yt_playlist.rec.chart_series import comparison_paths, frequency_polygon
from yt_playlist.rec.ticker import candle_geometry


def test_chart_formats_and_missing_evidence():
    templates = Path(__file__).resolve().parents[2] / 'src/yt_playlist/web/templates'
    env = Environment(loader=FileSystemLoader(templates), autoescape=True, undefined=StrictUndefined)
    bars = env.get_template('charts/bars.html').module
    meters = env.get_template('charts/meters.html').module
    assert 'width:33.33%' in bars.share_bar(1 / 3)
    assert 'width:33.3%' in bars.ranked_bar(1, 3, precision=1)
    assert 'width:0%' in bars.ranked_bar(0, 0)
    assert 'width: 0.0000%' in meters.fit_meter(0, 'sampled')
    assert 'width:84.0%' in meters.fractional_stars(8.4, 10)
    assert '—' in bars.provider_rate(None, 0, 0)
    assert '>0%<' in bars.provider_rate(0, 0, 5000)
    assert '&lt;0.1%' in bars.provider_rate(0, 1, 5000)
    row = dict(cat='New', close=.1, open=None, high=.1, low=.1, corpus_share=0, ratio=None, trend='flat')
    row['geo'] = candle_geometry(row, .5)
    mark = bars.ticker_bar(row, 'artist', 7, 30, True)
    assert 'tk-open' not in mark and 'tk-whisker' not in mark
    assert 'width:20.0%' in mark and 'Not in it' in mark
    row['open'] = row['low'] = 0
    row['geo'] = candle_geometry(row, .5)
    mark = bars.ticker_bar(row, 'artist', 7, 30, True)
    assert 'tk-open' in mark and 'tk-whisker' in mark


def test_radial_units_and_missing_comparisons():
    templates = Path(__file__).resolve().parents[2] / 'src/yt_playlist/web/templates'
    env = Environment(loader=FileSystemLoader(templates), autoescape=True, undefined=StrictUndefined)
    radial = env.get_template('charts/radial.html').module
    comparisons = env.get_template('charts/comparisons.html').module
    assert '--share:0%' in radial.percentage_ring(0, 'changed')
    assert '--share:100%' in radial.percentage_ring(100, 'changed')
    segments = [dict(title='One', percent=100 / 3, offset=0, is_other=False, percent_label='33%'),
                dict(title='Rest', percent=200 / 3, offset=100 / 3, is_other=True, percent_label='67%')]
    ring = radial.influence_donut(segments, 'Sources')
    assert 'stroke-dasharray="33.333333 66.666667"' in ring
    assert 'stroke-dasharray="66.666667 33.333333" stroke-dashoffset="-33.333333"' in ring
    assert '--playlist-c:var(--faint)' in ring
    empty = env.get_template('_partials/enrich_conflict_breakdown.html').render(total=0)
    assert 'enrich-support-ring' not in empty
    assert 'sound-dot' not in comparisons.signed_pair(None, None)
    assert 'left:0.000000%' in comparisons.signed_pair(None, 0)
    assert 'width:0%' in comparisons.interval_dot(0, 0, 0)


def test_comparison_paths_share_elapsed_time_and_fixed_scale():
    points = [dict(at=100, previous_score=0, score=1), dict(at=101, previous_score=.5, score=0)]
    assert comparison_paths(points, 100, 104) == {
        'previous_path': '40.00,160.00 195.00,90.00',
        'selected_path': '40.00,20.00 195.00,160.00',
    }
    assert comparison_paths(points[:1], 100, 100)['selected_path'] == '40.00,20.00'
    assert comparison_paths([], 100, 100) == {'previous_path': '', 'selected_path': ''}


def test_frequency_polygon_preserves_empty_bins_and_marks_only_observed_bands():
    empty = frequency_polygon([0] * 10)
    assert empty['points'] == '' and empty['markers'] == []
    plot = frequency_polygon([0, 0, 2, 0, 4, 0, 0, 0, 0, 0])
    assert plot['total'] == 6 and plot['peak'] == 4
    assert plot['points'] == '74,68 100,43 126,68 152,18 178,68'
    assert plot['markers'] == [{'x': 100, 'y': 43}, {'x': 152, 'y': 18}]
    assert frequency_polygon([1] + [0] * 9)['points'] == '48,18 74,68'
    assert frequency_polygon([0] * 9 + [1])['points'] == '256,68 282,18'
