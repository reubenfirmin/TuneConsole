"""Selection, delayed feedback, matching and source boundaries."""
from collections import defaultdict
from itertools import combinations

import numpy as np
import pytest

from .calibration_scenarios import selection_trial
from .selection_replay import (
    DAY, Listener, accepted, bounds, breadth, cards, chances, complete_lists,
    isolated, matched_slots, rank_card, sessions, weekly_cut,
)


def play(i,**extra):
    return dict(dict(id=i,artist=i,group='g',album=None,session=1,index=i,source='generated',
                     key='list',at=i,cut=0,ready=100,mature=8*DAY+120,marks=[]),**extra)


def test_expected_breadth_includes_every_way_of_breaking_a_tie():
    weights = chances([2,1,1,1,1,0])
    assert list(weights)==[1,.5,.5,.5,.5,0]
    artists = [1,1,2,2,None,3]
    expected = [len({1,artists[a],artists[b]}-{None}) for a,b in combinations(range(1,5),2)]
    assert breadth(weights,artists)==pytest.approx(np.mean(expected))


def test_bounds_cancel_missing_labels_shared_by_both_selections():
    assert bounds([1,1,0,1],[None,None,1,None])==pytest.approx([-1/3,0])
    assert bounds([1,1,1,1],[None]*4,[0]*4)==[0,0]
    assert bounds([1,1,1,1],[None]*4)==pytest.approx([-.25,.25])


def test_return_window_is_recomputed_with_only_the_allowed_sources():
    rows = [play(1,**{'return':1}),play(1,cut=DAY,source='album'),play(1,cut=8*DAY)]
    solo = isolated(rows,{'generated'})
    assert solo[0][0][1]['return']==0
    assert rows[0]['return']==1
    assert 'return' not in solo[8*DAY][0][1]
    assert isolated(rows,{'generated','album'})[0][0][1]['return']==1


def test_history_and_delayed_return_use_strictly_earlier_evidence():
    listener = Listener()
    r = play(1,complete=1,marks=[(90,'DISLIKE')],**{'return':1})
    listener.enqueue(1,r)
    listener.advance(r['ready'])
    assert listener.scores(r,DAY)['dates']==0 and not listener.marks
    listener.advance(r['mature'])
    assert not listener.models['return'].counts
    assert listener.scores(r,DAY)['dates']==1
    assert listener.marks[1]==(90,'DISLIKE')
    listener.advance(r['mature']+1)
    assert listener.models['return'].counts['id',1][:2]==(1,1)
    assert listener.scores(r,9*DAY)==listener.scores(play(1,complete=0,like=1,index=90),9*DAY)


def test_last_fold_not_assumed_to_be_seven_days():
    folds = [dict(start=DAY,stop=9*DAY)]
    assert weekly_cut(8*DAY,folds)==DAY
    assert weekly_cut(0,folds)==-6*DAY


def test_aggregate_songs_once_and_respect_known_skulls():
    listener = Listener()
    listener.marks[5] = (0,'DISLIKE')
    records = defaultdict(list)
    rows = [play(1,complete=0),play(1,complete=1),*[play(i,complete=1) for i in range(2,6)]]
    sessions(records,listener,rows,DAY,{},'daily',DAY)
    assert records['daily_generated','complete'][0]['values']['neutral']==.75
    assert records['daily_generated','complete'][0]['values']['sequence']==pytest.approx(2/3)


def test_unknown_exit_remains_unknown_in_full_order():
    songs = [dict(id=i,credit=i,group='g') for i in range(1,5)]
    orders = defaultdict(list)
    data = dict(issued={'list':(0,[1,2,3,4])},archived={})
    complete_lists(orders,Listener(),[play(1,complete=1),play(2)],
                   {s['id']:s for s in songs},data,0,set())
    result, = orders['receipt']
    assert result['known']==1 and result['tracks']==4
    assert [result['lower'],result['upper']]==pytest.approx([-.25,1/6])


def test_group_choices_require_unique_offer_and_earlier_confirmation():
    mix = dict(at=9,groups=['a','b','c'],selected=1,baseline=[None]*3)
    menu = dict(fmt='mixes',offer=9,at=20)
    assert not list(cards([mix],[menu,menu],{}))
    card, = cards([mix],[menu],{})
    records = defaultdict(list)
    for cut in (20,21):
        rank_card(records,Listener(),card,[card],cut)
    before,after = records['group','first']
    assert before['values']['combined']==pytest.approx(1/3)
    assert after['values']['combined']==1


def test_like_or_completion_requires_coverage_and_skull_overrides():
    assert accepted(play(1,like=1,skull=0)) is None
    assert accepted(play(1,complete=1)) is None
    assert accepted(play(1,complete=0,like=1,skull=0))==1
    assert accepted(play(1,complete=1,like=1,skull=1))==0


def test_playback_control_keeps_slot_and_familiarity_fixed():
    records = defaultdict(list)
    candidates = [(play(i,like=int(i==1)),dict(dates=int(i==3),calibrated=int(i!=2),
                   incumbent=int(i!=1))) for i in range(1,5)]
    matched_slots(records,'daily',candidates,DAY,'like')
    values = records['daily_slots','like'][0]['values']
    assert values['calibrated']==pytest.approx(1/3)
    assert values['incumbent']==0
    assert values['calibrated_control']==values['incumbent_control']==pytest.approx(1/6)


def test_learned_order_uses_resolved_sessions_and_never_its_own_labels():
    listener = Listener()
    def batch(session):
        return [(play(i,session=session,ready=100*session+i,complete=int((i==1)==(session==1))),
                 dict(listener.scores(play(i),DAY),dates=int(i==1))) for i in range(1,5)]
    first = batch(1)
    listener.compare(first,0)
    assert all(s['learned']==0 for r,s in first)
    listener.advance(104)
    assert not listener.differences
    listener.advance(105)
    second = batch(2)
    listener.compare(second,DAY)
    assert second[0][1]['learned']>second[1][1]['learned']
    assert set(listener.differences)=={'complete'}
    listener.advance(205)
    third = batch(3)
    listener.compare(third,2*DAY)
    assert all(s['learned']==0 for r,s in third)


def test_unobserved_responses_cannot_identify_the_simulated_favorite():
    result = selection_trial('no_feedback',274700)
    assert result['learned']==result['calibrated']==result['neutral']
    assert result['learned_artists']==result['neutral_artists']
