"""Synthetic checks for the rating, retrieval and final-list experiments."""
import json

import numpy as np
import pytest

from .intent_inputs import digest, load
from .intent_lists import Batch, summarize
from .intent_models import current, evaluate, graph_scores, neighbors, retrieval, split
from .intent_home import compare
from . import artist_retrieval, track_retrieval
from yt_playlist.controllers.recommendation_evidence import RelationshipBaskets
from yt_playlist.rec.embedding_vectors import VectorSpace
from .intent_replay import (affinities, break_ties, collaborative, exposure_pools, hit, intent, measure,
                            graph_support, paired, percentile, position)


def test_relationship_queries_hold_out_lists_and_match_coverage():
    music = [list('abcd'), list('efgh'), list('ijkl')]
    groups = RelationshipBaskets([list('abcdef'), list('fedcba'), list('abcdxy')],
                                 music, [], [list('xyab')], [])
    empty = VectorSpace([], None, {})
    result = track_retrieval.compare(groups, 3, empty, .3, .5)
    assert result['queries'] == 1
    assert result['common'] == result['without_days']['vectors'] == 12
    assert result['with_days']['vectors'] == 14
    for name in ('with_days', 'without_days'):
        assert result[name]['svd'] == result[name]['cluster'] == 3
    ranked = [(key, 1.) for key in range(19)] + [('a', .5), ('b', .5)]
    assert track_retrieval.hits_at_20(ranked, {0, 'b'}) == 1.5


def test_artist_comparison_excludes_seeds_and_artists_missing_from_one_fit():
    artists = [f'artist-{i}' for i in range(60)]
    music = [[key, artists[(i + 1) % len(artists)]] for i, key in enumerate(artists)]
    days = [['extra', artists[0], artists[1]]]
    keys = [*artists[:12], 'extra']
    content = VectorSpace(keys, np.eye(len(keys)), {key: i for i, key in enumerate(keys)})
    playlists = [artists[:6], artists[5::-1], [*artists[:4], 'extra'], artists[12:20]]
    result = artist_retrieval.compare(playlists, music, days, content, .3)
    assert result['queries'] == 1 and result['common'] == 12
    assert result['with_days'] == 61 and result['without_days'] == 60
    for key in ('content', 'svd_without_days', 'svd_with_days', 'blend_without_days', 'blend_with_days'):
        assert result[key] == 3


def test_cutoff_uses_dated_actions_and_resolves_changes_in_each_period():
    facts = dict(timezone='UTC', catalog=[dict(key=str(i), id=i) for i in range(6)],
                 actions=[(1,'LIKE',0,1), (2,'DISLIKE',0,1), (3,'LIKE',1,1),
                          (4,'INDIFFERENT',1,1), (5,'LIKE',0,1), (5,'LIKE',1,1),
                          (6,'LIKE',2,1), (7,'DISLIKE',2,1), (8,'LIKE',3,1),
                          (9,'INDIFFERENT',3,1), (10,'LIKE',4,1)],
                 state=[('5','like','sync'), ('0','like','action'), ('absent','like','sync')],
                 starts=[(3,1,1), (4,4,1), (4,4,1), (4,3,2), (5,5,1)])
    assert current(facts)=={5:1,0:1}
    train, test, days, chosen, seen = split(facts,5,10)
    assert (train,test,chosen,seen)==({0:0},{2:0},{4},{0,1})
    assert days[2]=='1970-01-01'
    with pytest.raises(ValueError):
        split(dict(facts,actions=facts['actions']+[(9,'LIKE',2,2)]),5,10)


def test_self_similarity_does_not_reward_a_liked_recording_and_missing_is_neutral():
    matrix = np.array([[1.,0.],[0.,1.],[.6,.8],[0.,0.]])
    assert neighbors(matrix,{0,1,3})==pytest.approx([0,0,.7,0])
    assert neighbors(matrix,{0})==pytest.approx([0,0,.6,0])
    assert neighbors(matrix,set())==pytest.approx([0]*4)


def test_retrieval_uses_both_edge_directions_support_and_common_exclusions():
    matrix = np.array([[1.,0.],[.6,.8],[0.,0.],[.8,.6],[1.,0.]])
    edges = np.array([[1,0,900,500],[0,2,800,800],[0,3,1000,0],[0,4,950,950]])
    assert graph_scores(matrix,edges,{0})==pytest.approx([0,.45,.64,0,.9025])
    assert retrieval(matrix,edges,{0},{4})==dict(graph=[2,1],content=[3,1],union=[2,3,1])


def test_paired_ordering_gives_ties_half_credit_and_resamples_whole_days():
    result = evaluate({0:0,1:1,2:1},dict(other=np.array([0.,1.,1.]),likes=np.array([0.,0.,1.])),
                      {0:'A',1:'A',2:'A'})
    assert result['methods']['likes']['auc']==.75
    assert result['methods']['other']['delta_vs_likes']==[.25,.25]
    assert result['blocks']==1 and result['valid_draws']==2000


def test_frozen_input_tampering_is_detected(tmp_path):
    path = tmp_path/'facts.json'
    path.write_text('{}')
    (tmp_path/'manifest.json').write_text(json.dumps(dict(hashes={path.name:digest(path)})))
    path.write_text('{"changed":true}')
    with pytest.raises(ValueError,match='Changed frozen data'):
        load(tmp_path)


def test_preference_rank_is_independent_of_incidental_counts_and_original_position():
    comfort, explore = ('home','all','comfort'), ('home','all','explore')
    items = [dict(key='a',plays=100,playlists=['p']),dict(key='b',plays=0,playlists=[])]
    scores = {'a':.1,'b':.8}
    for pool in (items, [dict(t,plays=0,playlists=[]) for t in reversed(items)]):
        batch = Batch({comfort:pool,explore:pool},scores,{'a'})
        assert [t['key'] for t in batch.pools[comfort]]==['a']
        assert [t['key'] for t in batch.pools[explore]]==['b','a']
    assert items[0]['key']=='a'


def test_count_replaced_songs_per_card_separately_from_order_and_repeat_exposure():
    facts = dict(catalog=[dict(key=k,credit=i,genre='rock') for i,k in enumerate('abc')],
                 state=[('c','dislike',None)])
    panels = dict(current=dict(explore=[['a','b'],['a','b']]),
                  likes=dict(explore=[['b','a'],['a','c']]))
    report = summarize((facts,np.eye(3),None),dict(panels=panels,plays={'b':0}),
                       dict(pairs=[dict(seed='a',current='b',likes='c')]))
    result = report['explore']['likes']
    assert result['displaced']==result['unplayed']==result['dislikes']==1
    assert result['unique']==3 and result['duplicate']==0 and result['links']==2
    assert report['radio']['likes']['displaced']==1


def test_average_tie_credit_and_missing_support_do_not_depend_on_candidate_order():
    values = percentile(np.array([0.,1.,1.,np.nan]))
    assert values==pytest.approx([0.,.75,.75,.5])
    assert hit(values,1,1)==.5
    assert hit(values,3,2)==0
    assert hit(values,3,3)==1
    assert position([4.,4.,4.],0)==.5
    assert percentile(np.array([np.nan,3.]))==pytest.approx([.5,.5])


def test_group_assignment_stays_musical_when_signed_support_changes():
    rows = [dict(credit=a,group=g) for a,g in [('A',1),('B',1),('A',2),(None,None)]]
    labels = {0:1,1:0}
    assert affinities(rows,labels,'group')=={1:0.}
    before = intent(rows,labels,np.eye(4))
    assert before['intent']==pytest.approx([1/6,-1/6,1/6,0.])
    changed = intent(rows,{0:0,1:0},np.eye(4))
    assert changed['group']==pytest.approx([-.5,-.5,0,0])
    assert [r['group'] for r in rows]==[1,1,2,None]


def test_pagerank_restarts_from_group_members_even_when_playlist_weights_change():
    keys = list('abcdefgh')
    facts = dict(catalog=[dict(key=k,group='first' if k<'e' else 'last') for k in keys],
                 dim=2,params=dict(alpha=.85,iters=50,tol=1e-6,rank_depth=8))
    fold = dict(playlists=[keys[:4],keys[4:]],days={'a':20},
                baskets=[keys[:4],keys[4:],['d','f'],['a','d'],['e','h']])
    groups = {'first':keys[:4],'last':keys[4:]}
    a,walk = collaborative(facts,fold,groups,False)
    b,same = collaborative(facts,dict(fold,days={'f':25}),groups,False)
    assert walk==pytest.approx(same)
    assert not np.allclose(a,b)
    assert walk.max()==1


def test_heard_pool_keeps_only_prior_account_and_same_day_ten_minute_matches():
    facts = dict(actions=[(700,'LIKE',1,8),(720,'LIKE',2,8)],timezone='UTC',catalog=[dict(id=1),dict(id=2)])
    plays = [dict(played_at=at,account_id=account,recording_id=rid)
             for at,account,rid in [(100,8,1),(119,8,2),(200,7,2),(720,8,2),(800,8,3)]]
    result = exposure_pools(facts,dict(start=1,stop=1000),plays,[0,1],{0:1,1:1},
                            {0:'1970-01-01',1:'1970-01-01'})
    assert result==[([0,1],{0})]


def test_signed_metric_rewards_low_dislike_rank_and_weights_dates_equally():
    rows = [dict(day=d,n=3,rank={'svd':2,'intent':r},values={'svd':.5,'intent':(3-r)/2},y=y,hits={})
            for d,r,y in [('A',1,1),('A',3,0),('A',3,0),('B',3,1)]]
    result = measure(rows)
    assert result['methods']['intent']['mean']==.5
    assert result['methods']['intent']['delta']==0
    assert result['methods']['intent']['auc']==.75
    assert result['days']==2
    assert paired(rows,'svd')['methods']['svd']['interval']==[0,0]


def test_unpaired_home_card_is_a_failure():
    card = dict(lane='wheelhouse',epoch=0,items=[],group='A')
    with pytest.raises(ValueError,match='unpaired'):
        compare(dict(panels=dict(production=[card],intent=[dict(card,epoch=1)])))


def test_likeness_support_respects_weight_scope_time_and_signed_votes():
    edges = [(1,2,3.,1),(2,3,1.,1),(4,2,2.,2),(2,5,99.,1)]
    ids = {i+1:i for i in range(4)}
    degree, scores = graph_support(edges,ids,{0:1,2:0},4,cutoff=2)
    assert degree==pytest.approx([3,4,1,0])
    assert scores==pytest.approx([.25,.25,.25,0])
    same, reversed_votes = graph_support(edges,ids,{0:0,2:1},4,cutoff=2)
    assert same==pytest.approx(degree)
    assert reversed_votes==pytest.approx(-scores)
    assert graph_support(edges,ids,{0:1,2:0},4)[1][3]==pytest.approx(1/6)


def test_music_can_only_break_ties_for_equal_graph_support():
    scores = break_ties(np.array([0.,0.,.001,-1.]),np.array([1.,0.,0.,1.]))
    assert scores[2]>scores[0]>scores[1]>scores[3]
