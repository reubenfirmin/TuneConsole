"""Regression checks for attribution, censored outcomes and matched rankings."""
from copy import deepcopy

import numpy as np

from .intent_history import DAY, day
from .listening_inputs import attribute, response, source
from .listening_behavior import (deduplicate, fit, hops, links, midnight, outcomes, prepare,
                                 response_rates)
from .listening_report import compare, menus, select

T = midnight(1796300355)


def event(kind,at,**extra):
    return dict(dict(kind=kind,at=at,video_id='a',account_id=1,playlist_ytm_id='p',
                     rating_advance=False,position=1230,duration=1300),**extra)


def play(i,offset=0):
    return dict(id=i,at=T+offset,ready=T+offset+200,day=day(T+offset),key='p',
                session=1,index=i,source='generated',marks=[],like=0,skull=0,cut=midnight(T+offset))


def test_album_and_radio_precedence():
    assert source('p',1,{'p'},{'p'})=='radio'
    assert source('RDx',1,set(),set())=='radio'
    assert source('OLAK5uyx',1,set(),set())=='album'
    assert source('p',None,set(),{'p'})=='inferred'
    assert source('p',0,set(),{'p'})=='other'
    assert source(None,1,set(),set())=='unknown'


def test_intervening_play_closes_window_and_exit_is_unique():
    from collections import Counter
    plays = [dict(played_at=t,account_id=1,video_id=video,playlist_ytm_id='p')
             for t,video in [(T,'a'),(T+50,'b'),(T+70,'a')]]
    events = [event('state',T+1,account_id=2),event('next',T+2,playlist_ytm_id='q'),
              event('track_exit',T+51),event('next',T+53),event('track_exit',T+70),
              event('bye',T+1900)]
    result = list(attribute(plays,events,T+2000,Counter()))
    assert [row[1] for row in result]==[[events[2]],[],[events[4]]]


def test_counter_spans_multiple_tracks_and_audio_wins():
    end = event('track_exit',T+190)
    r = response([end],T,T+201,set(),T,200,None)
    assert r['complete'] and not r['consistent'] and r['seconds']==190
    assert 'pause' not in r
    r = response([end],T,T+201,set(),T,200,20)
    assert r['early'] and r['seconds']==20 and not r['complete']
    assert 'early' not in response([end],T,T+201,set(),T,None,None)
    assert 'complete' not in response([],T,T+201,set(),T,200,None)


def test_next_dedup_pause_and_rating_advance():
    events = [event('state',T+2,paused=1),event('state',T+4,paused=1),
              event('next',T+100),event('track_exit',T+101)]
    r = response(events,T,T+110,set(),T,200,None)
    assert r['late']==r['pause']==r['explicit']==1 and r['seconds']==100
    events.append(event('confirmed_rating',T+99,rating_status='DISLIKE'))
    r = response(events,T,T+110,{(T+99,'DISLIKE')},T,200,None)
    assert r['skull'] and not r['late'] and not r['explicit']
    r.update(day=day(T),key='p')
    assert response_rates([r,dict(r,marks=[(T+101,'INDIFFERENT')])])['skull']==0


def test_duplicates_and_right_censoring():
    sample = [play(1),play(1,60),dict(play(1,120),terminal='next'),play(1,DAY)]
    rows = list(deduplicate(sample))
    assert rows==[sample[0],sample[2],sample[3]]
    choices = dict(menus=[],actions=[dict(source='start',at=T+100,id=1)])
    outcomes(rows,choices,T+8*DAY+120,T,T)
    assert rows[0]['return']==1 and not rows[0]['request']
    assert 'request' not in rows[2] and 'return' not in rows[2]


def test_two_links_exclude_target_and_direct_neighbors():
    graph = links([(1,2,1,T),(1,3,1,T),(2,3,2,T),(2,4,1,T),(4,5,1,T+1)],T+1)
    direct,second = hops(graph,1)
    assert set(direct)=={2,3} and second=={4:.25}
    assert 5 not in graph


def test_history_uses_prior_dates_and_excludes_target():
    facts = dict(catalog=[dict(id=i,group='g',credit=1) for i in (1,2,3)],
                 edges=[(1,2,1,T+2*DAY),(2,3,1,T)])
    data = dict(albums=[(1,1),(1,2)],lists={},archived={},issued={})
    rows = [play(1),play(2,100),dict(play(2,300),ready=T+DAY),play(1,DAY)]
    prepare(rows,data,facts)
    assert rows[1]['x']['artist_count']==0
    x = rows[-1]['x']
    assert x['plays']==x['artist_count']==x['album_count']==x['one_count']==1
    assert x['dated_count']==x['two_count']==0


def test_unmatured_future_labels_cannot_change_prediction():
    rows = [dict(play(1,d*DAY),mature=T+(d+8)*DAY,request=d%2,x=dict(plays=d))
            for d in range(15)]
    changed = deepcopy(rows)
    for r in changed[6:]:
        r['request'] = 1-r['request']
    for sample in (rows,changed):
        for r in sample:
            r['x'].update({k:0 for k in ('days','lists','measured','complete','early','partial',
                          'late','explicit','progress','pause','tracked','like','skull','placed',
                          'front','taken','same_list','rest','recent','offers','offered_days',
                          'offered_front','play_per_offer')})
        fit(sample,T,T+15*DAY)
    assert rows[-1]['pred']['request']==changed[-1]['pred']['request']


def test_placement_without_play_and_later_versions_have_no_vote():
    facts = dict(catalog=[dict(id=1,group='g',credit=1)],edges=[])
    data = dict(albums=[],lists={'p':[(T+5,1,9)]},archived={'p':[1]},issued={})
    panels = [dict(surface='home',at=t,items=[(1,2)]) for t in (T-DAY,T,T+1)]
    r = play(1)
    prepare([r],data,facts,panels)
    assert r['x']['offers']==1 and not r['x']['plays'] and not r['x']['taken']
    assert 'position' not in r and r['archived']==1


def test_pair_direction_ties_distinct_tracks_and_sessions():
    rows = [dict(play(i),svd=v,ppr=v,early=y,pred={'early':{'full':.5}})
            for i,v,y in [(1,1,0),(2,0,1),(1,1,1)]]
    result = compare(rows,'early','legacy')
    assert result['pairs']==1 and result['methods']['legacy']['mean']==1
    assert np.isclose(result['methods']['full']['delta'],-.5)
    for i,r in enumerate(rows):
        r['session'] = i
    assert not compare(rows,'early')['days']


def test_breadth_pass_leaves_fixed_interests_untouched():
    rows = [dict(id=i,group=i//3,pred={'complete':{'interests':-i}}) for i in range(9)]
    assert [r['id'] for r in select(rows,'interests',True)]==[0,3,6,1,2]
    assert [r['id'] for r in rows]==list(range(9))


def test_equal_group_responses_get_equal_credit_regardless_of_summation():
    # Two completions on one song and six single completions plus one
    # unmeasured song each yield exactly one quarter after shrinkage.
    rows = [dict(play(i),group=g,complete=1,early=0)
            for g,ids in [('a',[1,1]),('b',range(2,8))] for i in ids]
    rows.append(dict(play(8),group='b'))
    for pick in range(3):
        offer = dict(at=T+DAY,groups=['a','b','c'],selected=pick,baseline=[1,1,1])
        scores = menus(rows,dict(mixes=[offer],catalog=[]),dict(menus=[]))
        assert scores['groups']['methods']['response']['mean']==(.75,.75,0)[pick]
