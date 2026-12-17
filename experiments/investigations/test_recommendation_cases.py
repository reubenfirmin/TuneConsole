"""Chronology and evidence boundaries for the three recommendation datasets."""

from collections import Counter

import pytest

from . import recommendation_cases as cases


def play(identity, at):
    return dict(account_id=1, playlist_ytm_id='list', video_id=str(identity), id=identity,
                recording_id=100 + identity, played_at=at)


def event(identity, kind, at, **details):
    return dict(id=identity, kind=kind, at=at, observed_at=at, opportunity_id='m',
                option_id='2', details=details, visible=[])


def test_cutoff_removes_late_evidence_before_attribution():
    menu = dict(id='m', format='radio', episode_id='episode', at=1, observed_at=1,
                options=[dict(id=oid, position=i, intent='seed') for i, oid in enumerate('123')],
                prediction_status='issued', prediction=['3', '2', '1'])
    subject = dict(account_id=1, video_id='2', playlist='list', choice_action_id='pick')
    events = [dict(event('seen', 'visible', 2), visible=['1', '2']),
              event('pick', 'choice', 3), event('again', 'choice', 4),
              event('start', 'start', 5, **subject),
              dict(event('late', 'visible', 2), visible=['3'], observed_at=9),
              event('rating:abc', 'save', 10, **subject, start_at=5),
              event('withdrawal', 'withdraw', 12, action_id='pick')]
    rating = dict(play(2, 5), kind='confirmed_rating', at=10, capture_id='abc',
                  rating_action_id=42, rating_status='LIKE', rating_source='action')
    data = dict(menus=[menu], events=events, plays=[play(2, 5)], outcomes=[rating], horizon=3600)
    early, stats = cases.build_split(data, 0, 10)
    choice, = early['menu']
    assert choice['displayed'] == ['1', '2'] and choice['forecast'] == ['2', '1']
    assert choice['choice'] == 'pick' and stats['coverage']['menu']['repeat'] == 1
    assert early['preference'][0]['bound'] == []
    later, _ = cases.build_split(data, 0, 11)
    assert later['preference'][0]['bound'] == [dict(action=42, status='LIKE', at=10)]
    assert later['menu'] == early['menu']
    other, _ = cases.build_split(data, 10, 13)
    assert not any(other.values())


def test_interval_dislikes_are_diagnostics_and_never_cross_replays():
    first = play(1, 1)
    replay = dict(first, id=2, played_at=6)
    rating = dict(first, kind='confirmed_rating', rating_source='api', rating_action_id=18,
                  rating_status='DISLIKE', at=7)
    end = dict(first, id=3, kind='ended', at=8)
    wrong = dict(rating, account_id=2, rating_action_id=19)
    rows = cases.preference_cases([first, replay], [rating, wrong, end], {}, Counter())
    assert not rows[0]['interval_only'] and not rows[1]['bound']
    assert rows[1]['interval_only'] == [dict(action=18, at=7, status='DISLIKE')]
    assert not cases.preference_cases([first], [rating], {}, Counter())[0]['interval_only']


def test_only_adjacent_plays_within_the_episode_form_history():
    plays = [play(i, i) for i in range(1, 13)]
    origin = dict(episode='ep', surface='radio', choice='seed', song_click=False, at=0)
    links = {p['id']: [(origin, dict(start=False, continuation=True, previous_at=p['played_at'] - 1))]
             for p in plays}
    rows = list(cases.continuity_cases(plays, links, Counter()))
    assert len(rows) == 11
    assert [p['play'] for p in rows[-1]['history']] == list(range(4, 12))
    assert rows[-1]['target_play'] == 12 and rows[-1]['transition'] == 'continuation'
    del links[2]
    links[4][0][1]['previous_at'] = 1
    links[5] = [(dict(origin, episode='other'), dict(start=True, continuation=False))]
    assert not list(cases.continuity_cases(plays[:6], links, Counter()))
    links[2] = [(dict(origin, choice='click', at=1.5, song_click=True), dict(start=True, continuation=False))]
    assert next(cases.continuity_cases(plays[:2], links, Counter()))['transition'] == 'track_click'
    plays[1]['played_at'] += cases.SESSION_GAP
    assert not list(cases.continuity_cases(plays[:2], links, Counter()))


def test_wrong_snapshot_is_rejected_before_evaluation(tmp_path):
    path = tmp_path / 'observations.json'
    path.write_text('{}')
    with pytest.raises(ValueError, match='reference observations'):
        cases.freeze(path)
