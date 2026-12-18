"""Synthetic checks for menu coverage and independent playback evidence."""

from zoneinfo import ZoneInfo

from .recommendation_audit import playback_index, ranking_baseline, summarize, trace_playback


def event(identity, event_type, at, **details):
    return dict(id=identity, kind=event_type, at=at, observed_at=at, opportunity_id='menu',
                option_id='b', details=details, visible=[])


def test_playback_requires_unique_onset_and_bound_receipts():
    subject = dict(account_id=1, video_id='video', playlist='list')
    start = event('start', 'start', 10, **subject)
    decision = dict(choice=event('selection', 'choice', 8), outcomes=[
        start, event('heard', 'experience', 10, **subject),
        event('exit', 'experience', 99, **subject, kind='track_exit', player_event_id=2, start_at=10),
        event('rating:abc', 'save', 25, **subject, start_at=10)])
    raw = dict(account_id=1, video_id='video', playlist_ytm_id='list')
    play = dict(raw, id=1, played_at=10, recording_id=52)
    end = dict(raw, id=2, at=99, kind='track_exit', position=98, duration=100,
               rating_advance=False, capture_id=None)
    like = dict(raw, id=3, at=25, capture_id='abc', rating_status='LIKE',
                rating_action_id=7, rating_source='action')
    data = dict(plays=[play], outcomes=[end, like])
    match, = trace_playback(decision, playback_index(data))
    assert match['start'] and match['exits'] == [(2, 'completion')] and match['likes'] == [7]

    end['playlist_ytm_id'] = 'other'
    like['account_id'] = 2
    match, = trace_playback(decision, playback_index(data))
    assert not match['exits'] and not match['likes']
    play['played_at'] = 11
    assert not trace_playback(decision, playback_index(data))
    assert len(trace_playback(decision, playback_index(data), tolerance=2)) == 1
    data['plays'].append(dict(play, id=4))
    assert not trace_playback(decision, playback_index(data), tolerance=2)


def test_only_timely_visible_alternatives_and_issued_predictions_count():
    menu = dict(id='menu', format='radio', episode_id='episode', at=1, observed_at=1,
                options=[dict(id=oid, position=i, intent='direction', active=i == 0)
                         for i, oid in enumerate('abcde')],
                prediction_status='issued', prediction=['a', 'c', 'b'])
    click = event('pick', 'choice', 10, episode_id='episode')
    events = [dict(event('panel', 'visible', 2, panel_only=True), visible=['d']),
              dict(event('shown', 'visible', 3), visible=['a', 'b', 'c']),
              dict(event('late', 'visible', 4), visible=['e'], observed_at=11),
              event('early', 'start', 9, choice_action_id='pick', episode_id='episode'), click]
    data = dict(menus=[menu], events=events, plays=[], outcomes=[], horizon=3600,
                since=0, until=100, timezone='UTC')

    def row():
        return summarize(data, ZoneInfo('UTC'))['choices']['radio'][0]

    result = row()
    assert result['start_before_choice_s'] == [1] and not result['start']
    assert (result['visible'], result['position'], result['rank']) == (2, 1, 2)
    menu['prediction'] = ['b']
    assert row()['rank'] is None
    click['details']['recording_key'] = 'song'
    assert not row()['comparable']


def test_menu_repeats_and_busy_days_do_not_dominate_baseline():
    first = dict(menu='one', rank=2, position=1, at=0)
    rows = [first, dict(first, rank=1), dict(first, menu='two'),
            dict(first, menu='three', rank=1, position=2, at=86400)]
    baseline = ranking_baseline(rows, ZoneInfo('UTC'))
    assert baseline['menus'] == 3 and baseline['days'] == 2
    assert baseline['score_first'] == 1 and baseline['display_first'] == 2
    assert baseline['average_difference'] == 0
