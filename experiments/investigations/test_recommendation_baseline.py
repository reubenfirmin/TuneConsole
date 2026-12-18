"""Checks for paired menu comparisons and day weighting."""

from zoneinfo import ZoneInfo

import pytest

from .recommendation_baseline import compare


def test_compare_only_identical_sets_by_day():
    row = dict(menu='one', displayed=['a', 'b'], forecast=['b', 'a'], selected='b', at=0)
    rows = [row, dict(row, menu='two'), dict(row, menu='three', at=86400, selected='a'),
            dict(row, menu='four', forecast=None)]
    options = [dict(id='a', position=2, score=0.2), dict(id='b', position=3, score=0.3),
               dict(id='hidden', position=1, score=1.)]
    offers = {item['menu']: dict(options=options) for item in rows}
    result = compare(rows, offers, ZoneInfo('UTC'))
    assert result['missing_forecast'] == 1 and result['retrieval_misses'] is None
    ranking = result['ranking']
    assert ranking['score_first'] == 2 and ranking['display_first'] == 1
    assert ranking['rank_daily_mrr'] == ranking['position_daily_mrr'] == .75
    assert sorted(ranking['omit_one_day'].values()) == [-.5, .5]
    assert compare(rows[-1:], offers, ZoneInfo('UTC'))['ranking'] is None
    with pytest.raises(ValueError, match='order'):
        compare([dict(row, forecast=['b', 'hidden'])], offers, ZoneInfo('UTC'))


def test_score_tie_preserves_display_order_without_inventing_second_day():
    row = dict(menu='m', displayed=['b', 'a'], forecast=['b', 'a'], selected='b', at=0)
    options = [dict(id='a', position=2, score=1.), dict(id='b', position=1, score=1.)]
    ranking = compare([row], {'m': dict(options=options)}, ZoneInfo('UTC'))['ranking']
    assert ranking['average_difference'] == 0 and ranking['omit_one_day'] is None
