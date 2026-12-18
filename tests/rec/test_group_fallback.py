"""Flat Home cards route allocation to a ready likeness group."""
import math
import random
from collections import defaultdict
from itertools import combinations
from types import SimpleNamespace

import pytest

from yt_playlist.rec import group_fallback, group_home, group_learning, home_cards


def test_choice_support_stays_with_the_displayed_current_group():
    head = {'groups': [
        {'group_id': 'one', 'size': 3, 'genres': [['House', 1.]]},
        {'group_id': 'two', 'size': 3, 'genres': [['House', 1.]]},
    ]}
    observation = {'option': {'id': 'card', 'group_id': 'one', 'label': 'House',
                              'genres': ['House']},
                   'opportunity': 'offer', 'selected': True, 'positive': 1.,
                   'negative': 0., 'day': 1, 'offer_at': 1., 'expires_at': 10.}
    result = group_learning.compile([observation], 2., head, params={},
                                    excluded=defaultdict(int))
    rows = {row['group_id']: row for row in result['rows']}
    assert rows['one']['picked'] == 1 and rows['one']['positive'] == 1.
    assert rows['two']['picked'] == 0 and rows['two']['positive'] == 0.
    assert 'generation' not in result
    assert all('version' not in row and 'shared_from' not in row for row in rows.values())


def test_nearest_ready_group_keeps_card_membership_truthful():
    adjacent = {
        1: [(2, .7, .5), (3, .4, .2)],
        2: [(1, .7, .5), (4, .6, .4)],
        3: [(1, .4, .2), (5, .9, .8)],
        4: [(2, .6, .4)], 5: [(3, .9, .8)],
    }
    assert group_fallback.destination(1, {1, 4, 5}, adjacent.get) == 1
    # Both ready destinations are two hops away; the stronger bottleneck wins.
    assert group_fallback.destination(1, {4, 5}, adjacent.get) == 4
    assert group_fallback.destination(1, {5}, adjacent.get, maximum_hops=1) is None
    assert group_fallback.destination(1, {5}, adjacent.get, maximum_hops=2) == 5


def test_unconnected_source_has_no_claim_on_another_group():
    assert group_fallback.destination(1, {2}, {}.get) is None


def test_stronger_two_hop_route_beats_a_weak_direct_crossing():
    adjacency = {1: [(2, .3, .3), (3, .8, .8)],
                 3: [(4, .7, .7)]}
    assert group_fallback.destination(1, {2, 4}, adjacency.get) == 4


def test_supported_crossing_beats_higher_likeness_with_little_evidence():
    adjacency = {1: [(2, .995, .195), (3, .8, .9)], 3: [(4, .7, .8)]}
    assert group_fallback.destination(1, {2, 3}, adjacency.get) == 3
    assert group_fallback.destination(1, {2, 4}, adjacency.get) == 4
    assert group_fallback.destination(1, {2}, adjacency.get) == 2


def test_bounded_fallback_matches_exhaustive_paths_with_competing_support():
    adjacency = {
        1: [(2, .8, .1), (3, .7, .9), (5, .4, .8)],
        2: [(4, .6, .9), (3, .7, .1)],
        3: [(4, .6, .8), (2, .5, .9)],
        4: [(5, .9, .9)],
        5: [(1, .4, .8)],
    }

    def exhaustive(source, ready, maximum_hops):
        paths = [(source, 1., 1.)]
        candidates = []
        for hops in range(maximum_hops + 1):
            candidates.extend((likeness * support, likeness, support, -hops, -group, group)
                              for group, likeness, support in paths if group in ready)
            paths = [(other, min(likeness, edge_likeness), min(support, edge_support))
                     for group, likeness, support in paths
                     for other, edge_likeness, edge_support in adjacency.get(group, ())]
        return max(candidates)[-1] if candidates else None

    for size in range(6):
        for chosen in combinations(range(1, 6), size):
            for hops in range(1, 4):
                for source in range(1, 6):
                    assert group_fallback.destination(source, chosen, adjacency.get,
                                                       maximum_hops=hops) == exhaustive(source, chosen, hops)


def test_selected_unready_group_routes_to_its_ready_neighbor_without_trying_every_group():
    data = {'preview': {'groups': [
        {'id': 1, 'group_id': 'small', 'display': True},
        {'id': 2, 'group_id': 'ready', 'display': True}]},
        'allocation': {'small': 1.}, 'base_allocation': {'small': .4, 'ready': .6}}
    pools = {'small': [1], 'ready': [1, 2, 3, 4]}
    connections = []

    def neighbors(identity):
        connections.append(identity)
        return {1: [(2, .2, .1)]}.get(identity)

    version, items, allocation = group_home._choose_group(
        data, set(), random.Random(1), pools.get, neighbors, minimum=4)
    assert version == 'ready' and items == pools['ready']
    assert allocation == {'baseline': .4, 'projected': 1.}
    assert connections == [1]


def test_weighted_draw_assembles_only_the_winner_when_it_can_fill():
    groups = [{'id': index, 'group_id': str(index)} for index in range(100)]
    data = {'preview': {'groups': groups}, 'allocation': {str(index): 1. for index in range(100)}}
    assembled = []

    def tracks(version):
        assembled.append(version)
        return list(range(12))

    def unexpected(_identity):
        pytest.fail('A full selected group needs no neighborhood query')

    first = group_home._choose_group(data, set(), random.Random(17), tracks, unexpected, minimum=12)
    assert assembled == [first[0]]
    again = group_home._choose_group(data, set(), random.Random(17), tracks, unexpected, minimum=12)
    assert again == first
    other = group_home._choose_group(data, {first[0]}, random.Random(17), tracks, unexpected, minimum=12)
    assert other[0] != first[0]


def test_vibe_fit_can_change_the_weighted_winner_without_assembling_every_group():
    groups = [{'id': index, 'group_id': str(index)} for index in range(30)]
    data = {'preview': {'groups': groups}, 'allocation': {str(index): 1. for index in range(30)}}
    # Equal allocation: ordinary selection picks group 0. A better Vibe fit
    # makes group 1 win; the remaining groups cannot beat either draw.
    draws = [math.exp(-1), math.exp(-1.5), *([math.exp(-10)] * 28)]
    pools = {str(index): [{'fit': 1. if index == 1 else 0.}] * 12 for index in range(30)}
    assembled = []

    def tracks(version):
        assembled.append(version)
        return pools[version]

    def choose(affinity=None):
        values = iter(draws)
        return group_home._choose_group(data, set(), SimpleNamespace(random=lambda: next(values)),
            tracks, lambda _identity: pytest.fail('Full groups need no graph read'),
            minimum=12, affinity=affinity)

    assert choose()[0] == '0'
    assert assembled == ['0']
    assembled.clear()
    assert choose(lambda track: track['fit'])[0] == '1'
    assert assembled == ['0', '1']


def test_flat_home_inputs_and_completed_card_keep_stable_identity(monkeypatch):
    head = {'groups': [{'id': 1, 'group_id': 'current', 'name': 'Current group',
                        'size': 12, 'display': True}]}
    monkeypatch.setattr(group_learning, 'mix_allocation',
                        lambda *_args, **_kwargs: {'current': 1.})
    monkeypatch.setattr(group_learning.choice_bandit, 'parameters', lambda _store: {})
    monkeypatch.setattr(group_home.live_group_queries, 'adjacency_map',
                        lambda _conn: pytest.fail('Group inputs must not build graph relationships'))
    monkeypatch.setattr(group_home.mode_rules, 'bundle_metadata',
                        lambda _store, **_kwargs: {'comfort_pool': 0})
    store = SimpleNamespace(conn=object(), recommendations=SimpleNamespace(
        available=lambda _surface: True))
    data = group_home.inputs(store, 100., {
        'group_head': head, 'vibe_rank': SimpleNamespace(preset=None)})
    assert 'recommendation_generation' not in data
    assert data['by_version']['current']['name'] == 'Current group'
    assert 'generation' not in data['preview']
    assert data['context']['musical_groups'] == [
        {'group_id': 'current', 'name': 'Current group', 'size': 12}]
    card = {'lane': 'explore', 'mode_id': None, 'ranker': 'musical-group',
            'group_id': 'current', 'allocation_evidence': {'projected': 1.}}
    proto = home_cards.complete_card_values(card, {}, None, None, 'shuffle', {})
    assert proto['recipe']['group_id'] == proto['group_id'] == 'current'
    assert 'group_version' not in proto and 'group_generation' not in proto


def test_comfort_reads_only_the_winning_group_then_borrows_if_needed(store, monkeypatch):
    from tests.group_support import library
    from yt_playlist.rec import stored_groups
    from yt_playlist.repos import live_group_queries

    library(store)
    data = group_home.inputs(store, 1100)
    first, second = data['preview']['groups']
    data['allocation'] = {first['group_id']: 1.}
    membership = live_group_queries.member_keys(store.conn)
    observed = []
    monkeypatch.setattr(group_home, 'library_lanes', lambda *_: ['comfort'])
    monkeypatch.setattr(live_group_queries, 'adjacent_groups', lambda *_: [(second['id'], 1., 1.)])

    def comfort(_reader, tracks, _now):
        observed.append({membership[track['key']] for track in tracks})
        return tracks[:limit]

    monkeypatch.setattr(stored_groups, 'comfort_tracks', comfort)
    for limit in (32, 8):
        observed.clear()
        card, = group_home.assemble(store, 1100, 0, data, by_group=True)
        assert len(card['tracks']) == 12
        assert observed == ([{first['group_id']}] if limit == 32 else
                            [{first['group_id']}, {second['group_id']}])
