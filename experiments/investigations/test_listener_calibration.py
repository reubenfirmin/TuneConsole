"""Guard against leaking future responses or learning taste from placement."""
from copy import deepcopy

import numpy as np
import pytest

from .calibration_scenarios import schedule, slate, trial
from .listener_calibration import DAY, Rates, evaluate, features, metrics, replay


def play(date,track,**values):
    cut = date*DAY
    return dict(day=str(date),cut=cut,at=cut+100*track,ready=cut+100*track+60,
                mature=cut+8*DAY+120,id=track,source='album',artist=1,marks=[],**values)


def test_unknown_outcomes_do_not_count_as_failures():
    rows = [play(0,1),play(1,1,complete=1),play(1,1,complete=0),play(2,1,complete=0)]
    records = replay(rows)
    assert len(records)==2
    assert [r[-1]['personal'] for r in records]==[.5,.75]
    assert not replay([play(0,1),play(1,2)])


def test_day_and_live_update_boundaries():
    rows = [play(0,1,early=1),play(0,2,early=0)]
    assert replay(rows)[1][-1]['personal']==.5
    assert replay(rows,live=True)[1][-1]['personal']==.75
    rows[0]['ready'] = rows[1]['at']
    assert replay(rows,live=True)[1][-1]['personal']==.5


def test_returns_must_mature_and_future_labels_cannot_affect_predictions():
    rows = [play(d,1,**{'return':1}) for d in (0,7,8,9)]
    records = replay(rows)
    assert [r[-1]['personal'] for r in records]==[.5,.5,.5,.75]
    changed = deepcopy(rows)
    changed[0]['return'] = 0
    assert [r[-1] for r in records[:3]]==[r[-1] for r in replay(changed)[:3]]


def test_both_isolated_clocks_exclude_returns_through_another_source():
    rows = [play(0,i,**{'return':1}) for i in (1,2)]
    rows += [dict(play(1,1),source='generated'),play(7,2),play(8,1)]
    result = evaluate(rows)
    assert result['album']['return']['events']==2
    for key in ('album_only','album_live'):
        assert result[key]['return']['events']==1
        assert result[key]['return']['n']==2


def test_placement_does_not_change_any_prediction():
    rows = [play(0,1,complete=1),play(1,2,complete=1),play(2,1,complete=0)]
    assert replay(rows)==replay([dict(v,key=i,position=i,exposure=i*100) for i,v in enumerate(rows)])
    assert features(rows[1],[rows[0]])['frequency']==1


def test_fallback_shrinkage_and_date_cap():
    m = Rates()
    for a,y in ((1,1),(1,1),(2,0)):
        x = {'artist':a}
        m.observe(x,y,m.predict(x,1),1)
    p = m.predict({'artist':1},2)
    assert p['artist2']>p['artist12']>p['artist48']>p['personal']
    assert p['artist_dates']<p['artist12']
    unknown = m.predict({'artist':None},2)
    assert unknown['artist12']==pytest.approx(unknown['personal'])
    assert Rates().predict({'artist':1},2)['artist_blend']==pytest.approx(.5)


def test_scoring_is_probability_error():
    x = metrics([('early','d','album',0,{'personal':.2}),('early','d','album',1,{'personal':.6})])
    assert x['n']==2 and x['days']==1
    assert x['models']['personal']['brier']==pytest.approx(.10)


def test_same_artist_can_fill_a_slate_and_diversity_is_conditional():
    assert slate([.9,.25],[0,1],.05)==[0]*5
    assert slate([.9,.87],[0,1],.05)==[0,1,0,1,0]
    assert slate([.9,.87],[],.05)==[]
    assert slate([.9,.87],[1],.05)==[1]*5


def test_scenarios_preserve_unknowns_and_match_playback_schedule():
    seed = lambda:np.random.default_rng(2747)
    _,artists,observed = schedule('no_feedback',5,seed())
    assert not observed
    assert np.array_equal(artists,schedule('generated_narrow',5,seed())[1])
    assert trial('one_artist_albums',5)['adaptive_artists']==1
