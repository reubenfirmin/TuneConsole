"""Choice learning keeps stable current group identities distinct."""
from types import SimpleNamespace
from collections import Counter

import pytest

from yt_playlist.rec import group_learning, group_viz


def test_same_genre_groups_keep_separate_choice_evidence_after_new_group_arrives(monkeypatch):
    head = {'groups': [
        {'group_id': 'a', 'name': 'First', 'size': 20, 'genres': [('House', 1.)]},
        {'group_id': 'b', 'name': 'Second', 'size': 10, 'genres': [('House', 1.)]}]}
    observations = [
        {'opportunity': 'shown', 'option': {'id': group_id, 'group_id': group_id,
         'label': 'House', 'genres': ['House']},
         'positive': .25 if group_id == 'a' else 0.,
         'negative': .25 if group_id == 'b' else 0., 'selected': group_id == 'a',
         'day': 0, 'offer_at': 100., 'expires_at': 1000.}
        for group_id in ('a', 'b')]
    state = group_learning.compile(observations, 200., head, params={}, excluded={},
                                   axes={'house': ('electronic', 'house')})
    rows = {row['group_id']: row for row in state['rows']}
    assert rows['a']['positive'] == .25 and rows['a']['negative'] == 0
    assert rows['b']['positive'] == 0 and rows['b']['negative'] == .25
    assert all('version' not in row and 'shared_strength' not in row for row in rows.values())
    assert 'generation' not in state
    allocation = group_learning.allocation(head, state)
    assert allocation['a'] > 2 * allocation['b']
    assert sum(allocation.values()) == pytest.approx(1.)

    monkeypatch.setattr(group_learning.choice_bandit, 'parameters', lambda _store: {})
    cache = {}
    store = SimpleNamespace(
        rec_proposals=SimpleNamespace(get_proposals=lambda _key: state),
        genres=SimpleNamespace(feature_axes=lambda _labels: {'house': ('electronic', 'house')}),
        memoized_read=lambda key, build: cache.setdefault(key, build()))
    newer = {'groups': [*head['groups'],
                        {'group_id': 'c', 'name': 'Third', 'size': 5, 'genres': [['House', 1.]]}]}
    current = group_learning.current_state(store, newer, 201.)
    updated = {row['group_id']: row for row in current['rows']}
    assert updated['a']['positive'] == .25
    assert updated['b']['negative'] == .25
    assert updated['c']['positive'] == updated['c']['negative'] == 0

    compact = group_learning.current_state(store, newer, 201., estimates_only=True)
    assert compact == {'rows': [{'group_id': row['group_id'], 'estimate': row['estimate']}
                               for row in current['rows']]}
    assert group_learning.allocation(newer, compact) == group_learning.allocation(newer, current)
    # Expired evidence and a new group are interpreted exactly as in the report.
    assert group_learning.current_state(store, newer, 1001., estimates_only=True) == {}


def test_serving_estimates_preserve_day_limits_and_mixed_theme_choices():
    head = {'groups': [
        {'group_id': 'a', 'size': 10, 'genres': [('Rock', 1.)]},
        {'group_id': 'b', 'size': 10, 'genres': [('Rock', 1.)]},
        {'group_id': 'c', 'size': 10, 'genres': [('Jazz', 1.)]}]}

    def observation(menu, day, label, positive, negative):
        return {'opportunity': menu, 'day': day, 'offer_at': 100., 'expires_at': 1000.,
                'positive': positive, 'negative': negative, 'selected': bool(positive),
                'option': {'id': label, 'label': label}}

    observations = [
        observation('mixed', 0, 'Rock', .4, 0.),
        observation('mixed', 0, 'Classic Rock', 0., .6),
        observation('same-day', 0, 'Rock', 1., 0.),
        observation('next-day', 1, 'Rock', 0., 1.),
        observation('neutral', 2, 'Jazz', 0., 0.),
        observation('unmapped', 2, 'Unknown', 1., 0.)]
    full = group_learning.compile(observations, 200., head, params={}, excluded=Counter())
    compact = group_learning.compile(observations, 200., head, params={}, excluded=Counter(),
                                      estimates_only=True)
    assert compact == {'rows': [{'group_id': row['group_id'], 'estimate': row['estimate']}
                               for row in full['rows']]}
    assert all(row['estimate'] == .5 for row in compact['rows'])


def test_interleaved_menus_preserve_themes_and_daily_limits():
    head = {'groups': [{'group_id': 'a', 'genres': [('Rock', 1.)]},
                       {'group_id': 'b', 'genres': [('Rock', 1.)]}]}

    def choice(menu, day, label, positive, negative, group=None):
        return {'opportunity': menu, 'day': day, 'offer_at': 100., 'expires_at': 1000.,
                'positive': positive, 'negative': negative, 'selected': bool(positive),
                'option': {'id': label, 'label': label, 'group_id': group}}

    observations = [
        choice('mixed', 1, 'Rock', 0., 1.),
        choice('other', 1, 'A', .25, .125, 'a'),
        choice('repeat', 2, 'A', .5, 0., 'a'),
        choice('mixed', 1, 'Classic Rock', 1., 0.),
        choice('repeat', 2, 'A', 0., .5, 'a'),
        choice('mixed', 1, 'Indie Rock', 0., 1.),
        choice('mixed', 2, 'B', 0., .25, 'b'),
    ]
    full = group_learning.compile(observations, 200., head, params={}, excluded={})
    a, b = full['rows']
    # Mixed headings cancel only their own negative. A repeated heading
    # retains both responses, and the same menu ID on another day is separate.
    assert (a['positive'], a['negative'], a['days'], a['menus']) == (1., .625, 2, ['mixed', 'other', 'repeat'])
    assert (b['positive'], b['negative'], b['days'], b['menus']) == (.5, .25, 2, ['mixed'])
    assert group_learning.compile(iter(observations), 200., head, params={}, excluded={}, estimates_only=True) == {
        'rows': [{'group_id': 'a', 'estimate': 2. / 3.625}, {'group_id': 'b', 'estimate': 1.5 / 2.75}]}


def test_choice_chart_distinguishes_observed_offers_from_response_days():
    head = {'groups': [{'group_id': gid, 'name': gid, 'size': 10, 'display': True}
                       for gid in ('responded', 'seen', 'untried')]}
    observations = [{'opportunity': str(i), 'day': day, 'offer_at': 100., 'expires_at': 1000.,
                     'positive': positive, 'negative': negative, 'selected': bool(positive),
                     'option': {'id': gid, 'group_id': gid}}
                    for i, (gid, day, positive, negative) in enumerate([
                        ('responded', 0, .25, 0.), ('responded', 0, .25, 0.),
                        ('responded', 1, 0., .25), ('seen', 0, 0., 0.)])]
    state = group_learning.compile(observations, 200., head, params={}, excluded={})
    result = group_viz.choice_facts(200., head, state, parameters={}, window=90)
    rows = {row['mode_id']: row for row in result['rows']}
    assert (rows['responded']['offered'], rows['responded']['picked'], rows['responded']['days']) == (3, 2, 2)
    assert rows['responded']['estimate'] == .5  # Balanced responses still earn a score.
    assert rows['seen']['has_evidence'] and rows['seen']['days'] == 0
    assert rows['seen']['estimate'] == .5
    assert not rows['untried']['has_evidence'] and rows['untried']['days'] == 0
