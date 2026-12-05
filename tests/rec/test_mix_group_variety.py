"""Mix Tapes keep a musical anchor while finding other performers nearby."""
from collections import Counter
from types import SimpleNamespace

import pytest

from yt_playlist.rec import artist_variety, group_home, rec_params, stored_groups


def tracks(artist, count, *, start=0):
    return [{'key': f'{artist}-{index}', 'artist': artist, 'artist_ids': [artist],
             'album': f'{artist}-album-{index}', 'pool_rank': index}
            for index in range(start, start + count)]


def context(adjacency):
    groups = [{'id': index, 'group_id': str(index)} for index in range(1, 6)]
    return {'by_version': {group['group_id']: group for group in groups},
            'preview': {'groups': groups}, 'adjacency': adjacency}


@pytest.mark.parametrize('vibe', [False, True])
def test_artist_pressure_traverses_a_repeating_neighbor_to_related_alternatives(vibe):
    data = context({1: [(2, .9, .9), (4, .2, .1)], 2: [(1, .9, .9), (3, .8, .8)],
                    3: [(2, .8, .8)]})
    groups = {'1': tracks('Underworld', 30),
              '2': tracks('Underworld', 20, start=30),
              '3': [row for index in range(5) for row in tracks(f'Electronic {index}', 2)],
              '4': tracks('Distant', 20), '5': tracks('Disconnected', 20)}
    result = group_home._group_tracks('1', groups, data, 2, 2,
                                     neighbors=data['adjacency'].get,
                                     order=(lambda rows: list(reversed(rows))) if vibe else None)
    counts = Counter(performer for row in result for performer in artist_variety.members(row))
    assert len(result) == 12
    assert counts == {'Underworld': 2, **{f'Electronic {index}': 2 for index in range(5)}}
    assert set(row['key'] for row in result) <= {row['key'] for row in groups['1'] + groups['3']}


def test_diverse_anchor_needs_no_neighbor_tracks():
    data = context({1: [(2, .9, .9)]})
    groups = {'1': [row for index in range(12) for row in tracks(f'Artist {index}', 2)],
              '2': tracks('Neighbor', 30)}
    assert group_home._group_tracks('1', groups, data, 2, 2,
                                    neighbors=lambda _group: pytest.fail('Diverse anchor needs no graph read')) == groups['1']


def test_collaborators_and_album_caps_apply_across_group_boundaries():
    data = context({1: [(2, .9, .9)]})
    collaborations = [{**row, 'artist_ids': ['Underworld', f'Guest {index}']}
                      for index, row in enumerate(tracks('Different credit', 15))]
    same_album = [{**tracks(f'Album artist {index}', 1)[0], 'album': 'Compilation'}
                  for index in range(8)]
    alternatives = [tracks(f'Other {index}', 1)[0] for index in range(8)]
    groups = {'1': tracks('Underworld', 25), '2': collaborations + same_album + alternatives}
    result = group_home._group_tracks('1', groups, data, 2, 2, neighbors=data['adjacency'].get)
    counts = Counter(performer for row in result for performer in artist_variety.members(row))
    assert len(result) == 12 and counts['Underworld'] == 2
    assert max(counts.values()) == 2
    assert sum(row['album'] == 'Compilation' for row in result) == 2
    assert not any(row['artist'] == 'Different credit' for row in result)


@pytest.mark.parametrize('connected', [False, True])
def test_genuine_related_scarcity_still_fills_without_borrowing_disconnected_music(connected):
    data = context({1: [(2, .9, .9)]} if connected else {})
    groups = {'1': tracks('Underworld', 30), '2': tracks('Underworld', 20, start=30),
              '5': [tracks(f'Unrelated {index}', 1)[0] for index in range(20)]}
    result = group_home._group_tracks('1', groups, data, 2, 2, neighbors=data['adjacency'].get)
    assert len(result) == len({row['key'] for row in result}) == 12
    assert {row['artist'] for row in result} == {'Underworld'}


def test_confirmed_versions_cannot_reenter_through_an_adjacent_group():
    data = context({1: [(2, .9, .9)]})
    anchor = tracks('Underworld', 20)
    versions = tracks('Version credit', 12)
    alternatives = [tracks(f'Other {index}', 1)[0] for index in range(10)]
    policy = {'confirmed_memberships': {row['key']: ['same-song'] for row in anchor + versions}}
    groups = {'1': anchor, '2': versions + alternatives}
    result = group_home._group_tracks('1', groups, data, 2, 2,
                                     neighbors=data['adjacency'].get, version_policy=policy)
    assert len(result) == 11, 'Confirmed versions remain excluded even if that leaves a short mix'
    assert sum(row['key'] in policy['confirmed_memberships'] for row in result) == 1


def test_vibe_artist_pressure_uses_only_fitting_eligible_neighbor_tracks(monkeypatch):
    data = context({1: [(2, .9, .9)], 2: [(1, .9, .9), (3, .8, .8)]})
    for group in data['preview']['groups']:
        group.update(name=f"Group {group['id']}", display=True)
    data.update(meta={}, vibe_rank=SimpleNamespace(preset='uplift'),
                recommendation_generation=1, allocation={'1': 1.})
    pools = {'1': tracks('Underworld', 25), '2': tracks('Wrong vibe', 25),
             '3': [row for index in range(6) for row in tracks(f'Related {index}', 2)]}
    affinities = {row['key']: .1 if row['artist'] == 'Wrong vibe' else .9
                  for rows in pools.values() for row in rows}
    selection = SimpleNamespace(preset='uplift', affinities=affinities,
        load_lanes=lambda *_args, **_kwargs: ({'wheelhouse': []}, {}),
        lane_eligibility=lambda _ranks: None, lane_groups=lambda *_args, **_kwargs: pools,
        hydrate=lambda _cards: None)
    selection.vibe_order = stored_groups.Selection.vibe_order.__get__(selection)
    monkeypatch.setattr(group_home, 'library_lanes', lambda *_args: ['wheelhouse'])
    selection.reader = SimpleNamespace(conn=None)
    monkeypatch.setattr(group_home.live_group_queries, 'adjacent_groups',
                        lambda _conn, identity: data['adjacency'].get(identity, []))
    monkeypatch.setattr(rec_params, 'get_param', lambda _store, _name: 2)
    card, = group_home._assemble(None, 0, data, (), (), selection, None, boundary=.8)
    assert card['group_id'] == '1'
    assert len(card['tracks']) == 12
    counts = Counter(performer for row in card['tracks'] for performer in artist_variety.members(row))
    assert counts['Underworld'] == 2 and max(counts.values()) == 2
    assert all(affinities[row['key']] >= .8 for row in card['tracks'])


def test_temporal_fallback_keeps_wheelhouse_order_with_lightweight_candidate_facts():
    first, second, other = [{'key': key, 'year': 2000} for key in ('first', 'second', 'other')]
    ranks = {stored_groups.source(1, 'wheelhouse'): [first, second],
             stored_groups.source(1, 'explore'): [second, other, first]}
    assert stored_groups.lane_candidates(1, ranks, 'temporal') == [first, second, other]
