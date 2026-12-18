"""Evidence boundaries in the multidimensional listener replay."""
from collections import defaultdict

import numpy as np
import pytest

from .dimension_trials import (decisions, fatigue, lane_matches, once_per_day,
                               synthetic)
from .intent_history import DAY, day
from .listener_dimensions import (Snapshot, columns, concentration, predict,
                                  reliability)
from .selection_replay import Listener


def play(i,date=0,**kwargs):
    cut = date*DAY
    return dict(dict(id=i,at=cut+i,cut=cut,day=day(cut),ready=cut+300,session=date,
                     source='generated',marks=[],artist=i,album=None,group=i),**kwargs)


def test_observation_ready_exactly_at_cutoff_is_not_available():
    song = play(1,complete=1,like=1,marks=[(120,'LIKE')],ready=DAY)
    snap = Snapshot([song],DAY,[song],[dict(surface='home',at=DAY,items=[(1,1)])])
    assert snap.describe(song)==Snapshot([],DAY).describe(play(1))
    assert not snap.marks
    assert snap.support(song)==(0,'unknown')


def test_recent_history_ages_and_rating_withdrawal_removes_the_vote():
    song = play(1,complete=1,marks=[(150,'LIKE')])
    current = Snapshot([song],7*DAY).describe(song)
    assert current['appetite','id','LIKE'][0]>0
    assert current['affinity','id','LIKE'][0]==0
    assert Snapshot([song],8*DAY).describe(song)['affinity','id','LIKE'][0]>0
    history = [song,play(1,8,marks=[(8*DAY+30,'INDIFFERENT')])]
    assert Snapshot(history,9*DAY).describe(song)['affinity','id','LIKE'][0]==0


def test_support_counts_independent_dates_and_penalizes_disagreement():
    a,b,c = play(1,complete=1),play(2,artist=1,complete=1),play(2,1,artist=1,complete=0)
    assert Snapshot([a,b],DAY).support(a)==(1,'consistent')
    assert Snapshot([a,b,c],2*DAY).support(a)==(2,'mixed')
    assert reliability([1,1])>reliability([1])>reliability([])==0
    assert reliability([0,1])<reliability([1,1])


def test_independent_group_history_only_reaches_current_members():
    snap = Snapshot([play(1,complete=1)],12*DAY)
    member = snap.describe(play(2,group=1))
    other = snap.describe(play(2,group=2))
    assert member!=other
    ids = columns(list(member),'no_interest')
    assert [list(member.values())[i] for i in ids]==[list(other.values())[i] for i in ids]
    for arm in ('affinity','appetite','fatigue','familiarity'):
        assert all(list(member)[i][0]!=arm for i in columns(list(member),'no_'+arm))


def test_delayed_label_cannot_change_forecast_or_adaptive_weight():
    history = []
    for i in range(6):
        history.append(dict(x={('control','base','v'):(i,i)},cut=i*DAY,mature=(i+8)*DAY,
                            forecast={'return':dict(full=.2,fast=.8)},**{'return':int(i>0)}))
    def score():
        item = {}
        predict(history,[history[0]['x']],[item],10*DAY,('full',),('return',))
        return item['forecast']['return']
    original = score()
    history[2]['return'] = 0
    history[2]['forecast']['return']['fast'] = 0
    assert score()==original
    history[1]['return'] = 0
    assert score()!=original


def test_read_each_channel_once_even_when_the_first_exit_is_unknown():
    rows = [play(1,like=1),play(1,like=0,complete=1),play(1,complete=0)]
    a,b = once_per_day(rows,set())
    assert a['like']==1 and b['complete']==1 and 'like' not in b
    assert rows[1]['like']==0


def test_repeats_use_last_known_start_and_separate_navigation():
    rows = [play(1),play(2),play(1,at=80,complete=0,label='skip',explicit=1,early=1),
            play(1,1,complete=1,label='completion',early=0)]
    v = fatigue(rows)
    assert v['same_session']['n']==1 and v['between_1-5']['n']==1
    assert 'same_session_clean' not in v
    assert v['week_count_2_clean']['complete']==1


def test_pair_concentration_excludes_self_and_missing_artist():
    assert concentration([play(i) for i in range(9)]) is None
    assert concentration([play(i) for i in range(10)])==0
    assert concentration([play(i,artist=3) for i in range(10)]+[play(42,artist=None)])==1


def test_lane_attribution_requires_exact_unique_decision_and_playlist():
    obs = dict(menus=[dict(id=1,format='mixes',at=5,options=[dict(id='a',position=3)])],
               events=[dict(kind='choice',at=8,observed_at=10,opportunity_id=1,
                            option_id='a',details=dict(playlist_id=9))])
    pick = dict(position=3,lane='fresh')
    choice = dict(fmt='mixes',offer=5,at=10,picked=0,options=[pick])
    def lookup(*items,keys=('x',)):
        return lane_matches(obs,dict(menus=items),{9:set(keys)})
    assert lookup(choice)=={'x':(10,'fresh')}
    assert not lookup(choice,choice)
    assert not lookup(choice,keys=('x','y'))
    assert not lookup(dict(choice,at=8))
    pick['position'] = 1
    assert not lookup(choice)


def test_goals_score_the_same_alternatives_and_cannot_read_their_outcomes():
    rows = []
    for i in range(1,5):
        forecast = {k:{'full':0} for k in ('early','late','skull','return','complete','like')}
        forecast['complete']['full'] = i/4
        forecast['like']['full'] = (5-i)/4
        rows.append(play(i,lane='explore',complete=int(i==4),like=int(i==1),forecast=forecast))
    records = defaultdict(list)
    decisions(records,rows,Listener(),0,{},dict(surface_scores=dict(explore='like')))
    case, = records['lane_explore','like']
    assert case['values']['purpose']==pytest.approx(1/3)
    assert case['values']['full']==0
    assert case['values']['universal']==pytest.approx(.25)


def test_simulated_unobserved_responses_produce_neutral_ties():
    result = synthetic('no_feedback',274700)
    assert np.isclose(result['personal'],result['adaptive'])
    assert np.isclose(result['full_error'],result['personal_error'])
