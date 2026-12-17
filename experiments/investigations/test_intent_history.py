"""Checks for temporal boundaries, distinct votes and surface attribution."""
from datetime import datetime

import numpy as np
import pytest

from .intent_evidence import commands
from .intent_history import (DAY, ZONE, Catalog, clean_actions, corroborate, day, history, past,
                             placements, profiles)
from .intent_transfer import link_lists, menu_trials


T = datetime(2026,11,10,12,tzinfo=ZONE).timestamp()


def action(at,rid=1,source='start',delay=0):
    return dict(at=at,id=rid,source=source,ready=at+delay,day=day(at),
                features=[('song',rid)],vote=1)


def test_source_filters_and_proof_delay():
    def event(i,key,t,kind='start',generated=False,echo=False):
        return (i,kind,key,t,generated,echo)
    raw = [event('a','a',T),event('b','a',T+500),event('c','b',T+700),
           event('d','a',T+900,'save'),event('radio:x','a',T+1900),
           event('multi','a',T+2100),event('multi','b',T+2100),event('gen','a',T+3200,'save',True),
           event('e','b',T+3400,'save',echo=True),event('f','c',T+4000,'save')]
    events,loss = commands(raw,{'a':1,'b':2,'c':3},{1:[T+1200]},[T+700],T+DAY)
    assert [(r['id'],r['ready']) for r in events]==[(1,T+120),(3,T+4600)]
    assert loss['start_multiple']==loss['start_repeat']==loss['start_near_radio']==1
    assert loss['rating_echo']==loss['generated_or_radio_rows']==2


def test_no_batch_votes_or_duplicate_search_receipts():
    rows = [action(T,source='save'),action(T+10,2,'save'),action(T+90,3,'save'),
            action(T+21),action(T+22,2)]
    data = dict(actions=rows,menus=[dict(fmt='search',at=T,id=1)])
    assert list(clean_actions(data))==[rows[2],rows[4]]


def test_only_known_history_and_no_forward_withdrawal():
    facts = dict(catalog=[dict(id=1,credit=3,genre='Sound')],
                 actions=[(T,'LIKE',1,1),(T+30,'DISLIKE',1,1),(T+60,'INDIFFERENT',1,1)])
    events = history(facts,dict(actions=[],menus=[]))
    assert past(events,T)==[]
    assert past(events,T+30)[0]['vote']==1
    assert past(events,T+45)[0]['vote']==-1
    assert past(events,T+61)==[]
    assert not past([action(T,delay=120)],T+120)
    assert not past([action(T)],T+600,allowed={2})


def test_distinct_day_threshold_survives_inactivity_and_resets_on_contradiction():
    votes = [action(T+i*DAY) for i in range(3)]
    key = ('song',1)
    two = profiles(votes[:2],T+90*DAY)
    assert two['permanent'][key]==0
    assert two['two_days'][key]-two['stage'][key]==pytest.approx(1)
    assert profiles(votes,T+90*DAY)['permanent'][key]==1
    assert profiles(votes+[dict(action(T+91*DAY),vote=-1)],T+92*DAY)['permanent'][key]==0
    assert profiles([action(T),action(T+1),action(T+2)],T+3)['permanent'][key]==0
    assert profiles([action(T),action(T+DAY),action(T+30*DAY)],T+31*DAY)['permanent'][key]==0


def test_memory_boundaries_and_untimed_catalog_attributes():
    events = [action(T-DAY),action(T-3600,2),action(T-20,3)]
    p = profiles(events,T)
    assert p['now'][('song',3)]>0 and p['today'][('song',2)]>0 and p['recent'][('song',1)]>0
    assert p['now'][('song',2)]==p['today'][('song',1)]==0
    rows = [dict(id=1,plays=10),dict(id=2,playlists=['a'])]
    scores = Catalog(rows).scores({'test':{('song',2):1}},[0,1])
    assert list(scores['test'])==[0,1]
    assert placements(scores,1,-1)[0]['test']==0
    assert placements({'x':np.ones(3)},0)[0]['x']==.5


def test_clock_and_account_proof_cannot_cross_subjects():
    starts = [dict(i=0,at=T,day=day(T)),dict(i=0,at=T+900,day=day(T))]
    facts = dict(actions=[(T,'LIKE',5,9)],catalog=[dict(id=5)])
    plays = [dict(recording_id=rid,played_at=at,account_id=acct)
             for rid,at,acct in [(5,T+300,9),(5,T+920,8),(6,T+920,9),(5,T+1201,9)]]
    corroborate(starts,facts,plays)
    assert [(r['first'],r['corroborated']) for r in starts]==[(True,True),(False,False)]


def test_only_unambiguous_latest_list_before_action_within_window():
    event = action(T)
    first,second = [dict(at=t,items=[(1,4),(2,1)]) for t in (T-100,T-50)]
    assert list(link_lists([first,second],[event]))==[(second,event)]
    assert not list(link_lists([first,second,second],[event]))
    assert not list(link_lists([dict(first,at=T),dict(first,at=T-DAY-1)],[event]))


def test_offers_do_not_train_on_the_same_day_or_future_actions():
    options = [dict(lane=k,genres=['rock'],position=i,origin='rendered') for i,k in enumerate('ab',1)]
    menu = dict(offer=T,at=T+1,fmt='mixes',options=options,contexts={},picked=1,baseline=[None,None])
    rows = menu_trials(dict(menus=[menu,dict(menu,offer=T+30,at=T+32),
                                  dict(menu,offer=T+DAY,at=T+DAY+1)]),[])
    assert [r['values']['position'] for r in rows]==[.5,.5,1]
    assert all(r['subset'] is None and not r['covered'] for r in rows)
    assert rows[0]['values']['display']==0
