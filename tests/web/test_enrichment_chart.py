"""Run dates and counts retain their meaning on the shared chart."""

from yt_playlist.web.enrichment_chart import history_chart


def _run(start, finish, count):
    return {'started_at': start, 'finished_at': finish, 'count': count,
            'points': [{'t': start, 'n': 1}, {'t': finish, 'n': count}]}


def test_shared_axes_include_all_dates_runs_and_library_scale():
    day = 86400
    runs = [_run(index * day, (index + 1) * day, count)
            for index, count in ((0, 10), (40, 20), (100, 30))]
    chart = history_chart([{'t': 0, 'n': 80}, {'t': 101 * day, 'n': 100}], runs, 100)
    first, *repeats = chart['chart_series']
    assert len(repeats) == 3
    assert chart['run_ticks'][-1]['count'] == 100
    assert repeats[0]['x'] < repeats[1]['x'] < repeats[2]['x']
    assert repeats[0]['y'] > repeats[1]['y'] > repeats[2]['y']
    assert repeats[0]['y'] - repeats[1]['y'] > repeats[1]['y'] - repeats[2]['y']
    assert first['count'] == 100 and chart['latest_run_count'] == 30
    assert chart['chart_series'][chart['latest_series']]['count'] == 30


def test_single_timestamp_first_check_has_a_visible_point_and_integer_ticks():
    chart = history_chart([{'t': 1000, 'n': 1}], [], 1)
    first, = chart['chart_series']
    assert 72 < first['x'] < 1136
    assert 0 < first['y'] < chart['chart_bottom']
    assert [tick['count'] for tick in chart['run_ticks']] == [0, 1]
    assert len(chart['time_ticks']) == 1


def test_dense_and_overlapping_runs_keep_hover_details_without_right_hand_labels():
    runs = [_run(1000, 1100, 10) for _ in range(30)]
    chart = history_chart([{'t': 900, 'n': 100}], runs, 100)
    assert len(chart['chart_series']) == 31
    assert all(item['label'] and item['count'] for item in chart['chart_series'])
    assert all('label_y' not in item and 'leader' not in item for item in chart['chart_series'])
    assert chart['chart_height'] <= 500
    assert chart['run_ticks'][-1]['count'] == 100
    assert chart['run_total'] == 30


def test_imported_checks_are_visible_without_claiming_a_known_run():
    earlier = {**_run(10, 20, 80), 'id': 'retained-repeat-checks'}
    tracked = {**_run(30, 40, 5), 'id': 'recorded'}
    chart = history_chart([{'t': 1, 'n': 100}], [earlier, tracked], 100)
    assert [item['label'] for item in chart['chart_series']][1] == 'Earlier checks'
    assert chart['run_total'] == 1 and chart['latest_run_count'] == 5
    assert chart['latest_series'] == 2


def test_latest_readout_uses_completion_time_rather_than_input_order():
    chart = history_chart([{'t': 0, 'n': 9000}],
                          [_run(1000, 1100, 210), _run(900, 950, 8000)], 10000)
    assert chart['latest_series'] == 1
    assert chart['latest_run_count'] == 210


def test_short_small_run_is_readable_alongside_months_of_large_runs():
    day = 86400
    first = [{'t': 0, 'n': 8000}, {'t': 160 * day, 'n': 8100}]
    old = {**_run(120 * day, 125 * day, 7900), 'id': 'old'}
    latest = {**_run(160 * day, 160 * day + 3600, 387), 'id': 'latest'}
    chart = history_chart(first, [old, latest], 10000)
    assert len(chart['chart_series']) == 3
    run = chart['chart_series'][-1]
    coordinates = [tuple(map(float, point[1:].split(','))) for point in run['path'].split()]
    assert coordinates[-1][0] - coordinates[0][0] > 100
    assert coordinates[0][1] - coordinates[-1][1] > 150
    assert run['points'] == latest['points']
    assert chart['run_ticks'][-1]['count'] == 10000
    assert chart['latest_run_count'] == 387
    assert chart['time_ticks'][0]['label'] != chart['time_ticks'][-1]['label']


def test_empty_history_and_zero_population_have_valid_axes():
    chart = history_chart([], [], 0)
    assert chart['chart_series'] == []
    assert [tick['count'] for tick in chart['run_ticks']] == [0, 1]
