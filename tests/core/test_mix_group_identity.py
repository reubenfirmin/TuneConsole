"""Compact choice menus keep the identity of the group shown to the listener."""
from yt_playlist.core import group_evidence, mix_choice_policy
from yt_playlist.rec import choice_bandit
from yt_playlist.rec.home_card_values import experiment_id


def test_compact_mix_option_retains_stable_group_identity():
    option = mix_choice_policy.visible_option({
        'id': 'card', 'label': 'A mix', 'note': '', 'intent': 'explore',
        'genres': ['House'], 'group_id': 'stable-group'})
    record = {'id': 'menu', 'format': 'mixes', 'precision': mix_choice_policy.PRECISION,
              'context': 'captured', 'options': [option]}
    facts = {'context': 'saved', 'context_at': 1, 'options': {
        'card': {'descriptor_id': 7, 'genres_complete': True, 'origin': 'rendered'}}}

    projected = mix_choice_policy.project(record, facts)
    assert projected['options'][0]['group_id'] == 'stable-group'
    assert projected['options'][0]['descriptor_id'] == 7


def test_same_genre_groups_remain_distinct_visible_alternatives():
    options = [{'id': group, 'group_id': group, 'intent': 'explore',
                'label': 'House', 'note': '', 'genres': ['House'],
                'genres_complete': True} for group in ('a', 'b')]
    params = dict.fromkeys(choice_bandit.WEIGHTS, 0.)
    params['choice'] = .25
    params['window_d'] = 1
    decision = ('shown', {'at': 10.}, 'a', {'a', 'b'}, 11., 10., 20., {})

    observations = list(choice_bandit.observations([decision], {}, params=params,
        expanded_options={'shown': options}))
    by_group = {row['option']['group_id']: row for row in observations}
    assert by_group['a']['positive'] == .25
    assert by_group['b']['negative'] == .25


def test_same_genre_cards_from_different_groups_have_distinct_option_ids():
    card = {'lane': 'explore', 'label': 'Explore', 'note': '', 'genres': ['House']}
    assert experiment_id({**card, 'group_id': 'a'}) != experiment_id({**card, 'group_id': 'b'})


def test_current_group_descriptor_does_not_create_a_historical_group_root():
    context = {'musical_groups': [{'group_id': 'a', 'name': 'A', 'size': 3}]}
    assert group_evidence.references(context) == (None, [])
