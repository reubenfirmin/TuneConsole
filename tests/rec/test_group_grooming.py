"""Placement must not mistake graph links for independent group evidence."""
from types import SimpleNamespace

from yt_playlist.rec.group_grooming import (NeighborEvidence, Placement, check_placement,
                                            propose_placement, select_placement)
from yt_playlist.rec.group_similarity import LikenessScore


def link(group, artist, strength, *evidence):
    return NeighborEvidence(group, artist, LikenessScore(strength, 1., evidence))


def test_two_tracks_by_one_artist_do_not_move_a_group():
    neighbors = [link('home', 1, .70, 'artist'),
                 link('other', 2, .86, 'independent_sound'),
                 link('other', 2, .84, 'independent_sound')]
    assert propose_placement('home', neighbors, {'home': 12, 'other': 3}) is None


def test_existing_artist_evidence_still_counts_without_home_audio():
    neighbors = [link('home', 1, .71, 'artist'),
                 link('other', 2, .72, 'independent_sound'),
                 link('other', 3, .73, 'independent_sound')]
    assert propose_placement('home', neighbors, {'home': 12, 'other': 3}) is None


def test_small_local_advantage_does_not_trigger_a_move():
    neighbors = [link('home', 1, .71, 'recognized_style'),
                 link('other', 2, .73, 'independent_sound'),
                 link('other', 3, .74, 'independent_sound')]
    assert propose_placement('home', neighbors, {'home': 12, 'other': 3}) is None


def test_size_selects_only_among_musically_plausible_destinations():
    neighbors = [link('home', 1, .60, 'artist'),
                 link('large', 2, .82, 'independent_sound'),
                 link('large', 3, .80, 'independent_sound'),
                 link('small', 4, .79, 'independent_sound'),
                 link('small', 5, .78, 'independent_sound'),
                 link('tiny_but_weak', 6, .68, 'independent_sound'),
                 link('tiny_but_weak', 7, .67, 'independent_sound')]
    result = propose_placement('home', neighbors,
                               {'home': 40, 'large': 100, 'small': 8, 'tiny_but_weak': 1})
    assert result.group == 'small'
    assert result.home_strength == .60
    assert result.destination_strength == .78


def test_ungrouped_recording_can_join_after_sound_evidence_arrives():
    assert propose_placement(None, [link('group', 2, .67, 'independent_sound'),
                                    link('group', 3, .66, 'measured_vibe')],
                             {'group': 20}).group == 'group'
    assert propose_placement(None, [link('group', 2, .67, 'recognized_style'),
                                    link('group', 3, .66, 'playlist')],
                             {'group': 20}) is None


def test_stable_integer_group_ids_are_valid_placement_targets():
    rows = sample_rows(6)
    proposal = propose_placement(4, [link(4, 1, .60, 'artist'),
                                     link(8, 2, .79, 'independent_sound'),
                                     link(8, 3, .77, 'independent_sound')],
                                 {4: 30, 8: 10})
    assert proposal.group == 8
    checked = check_placement(rows, 0, 4, proposal,
                              {4: [0, 1], 8: [2, 3, 4, 5]}, {1, 2, 3},
                              scorer=sample_scorer({'key-4': .77, 'key-5': .76}))
    assert checked.accepted


def test_singleton_does_not_join_group_on_unrepresentative_strong_links():
    rows = sample_rows(6)
    checked = check_placement(rows, 0, 4, Placement(8, 0., .79, 2),
                              {4: [0], 8: [2, 3, 4, 5]}, {2, 3},
                              scorer=sample_scorer({'key-4': .43, 'key-5': .40}))
    assert not checked.accepted
    assert checked.reason == 'weak-group-fit'


def sample_rows(count):
    return [SimpleNamespace(sound=SimpleNamespace(key=f'key-{index}'), artist=index)
            for index in range(count)]


def sample_scorer(strengths):
    return lambda _source, other: LikenessScore(strengths.get(other.sound.key, 0),
                                                1. if other.sound.key in strengths else 0.,
                                                ('independent_sound',)
                                                if other.sound.key in strengths else ())


def test_strong_local_links_do_not_override_worse_broader_group_fit():
    rows = sample_rows(7)
    members = {'home': [0, 1, 2], 'target': [3, 4, 5, 6]}
    proposal = Placement('target', .60, .80, 2)
    checked = check_placement(rows, 0, 'home', proposal, members, {5, 6},
                              scorer=sample_scorer({'key-1': .79, 'key-2': .75,
                                                    'key-3': .71, 'key-4': .70}))
    assert not checked.accepted
    assert checked.reason == 'current-group-fits'
    assert checked.current_fit > checked.destination_fit


def test_broader_group_fit_can_confirm_a_nontrivial_move():
    rows = sample_rows(7)
    members = {'home': [0, 1, 2], 'target': [3, 4, 5, 6]}
    checked = check_placement(rows, 0, 'home', Placement('target', .60, .80, 2),
                              members, {5, 6},
                              scorer=sample_scorer({'key-1': .64, 'key-2': .63,
                                                    'key-3': .85, 'key-4': .84}))
    assert checked.accepted
    assert checked.reason == 'better-group'


def test_small_broader_advantage_does_not_trigger_a_move():
    rows = sample_rows(7)
    members = {'home': [0, 1, 2], 'target': [3, 4, 5, 6]}
    checked = check_placement(rows, 0, 'home', Placement('target', .60, .80, 2),
                              members, {5, 6},
                              scorer=sample_scorer({'key-1': .76, 'key-2': .75,
                                                    'key-3': .78, 'key-4': .77}))
    assert not checked.accepted
    assert checked.reason == 'current-group-fits'


def test_final_placement_uses_broader_fit_before_size():
    rows = sample_rows(11)
    members = {'home': [0, 1, 2], 'small': [3, 4, 5, 6],
               'large': [7, 8, 9, 10]}
    neighbors = [link('home', 1, .60, 'recognized_style'),
                 link('small', 3, .84, 'independent_sound'),
                 link('small', 4, .83, 'independent_sound'),
                 link('large', 7, .81, 'independent_sound'),
                 link('large', 8, .80, 'independent_sound')]
    selected = select_placement(rows, 0, 'home', neighbors,
                                {'small': 3, 'large': 100}, members, {3, 4, 7, 8},
                                scorer=sample_scorer({'key-1': .60, 'key-2': .59,
                                                      'key-5': .66, 'key-6': .65,
                                                      'key-9': .84, 'key-10': .83}))
    assert selected[0].group == 'large'
    assert selected[1].destination_fit > .8


def test_final_placement_uses_size_when_broader_fits_are_close():
    rows = sample_rows(11)
    members = {'home': [0, 1, 2], 'small': [3, 4, 5, 6],
               'large': [7, 8, 9, 10]}
    neighbors = [link('home', 1, .60, 'recognized_style'),
                 link('small', 3, .84, 'independent_sound'),
                 link('small', 4, .83, 'independent_sound'),
                 link('large', 7, .81, 'independent_sound'),
                 link('large', 8, .80, 'independent_sound')]
    selected = select_placement(rows, 0, 'home', neighbors,
                                {'small': 3, 'large': 100}, members, {3, 4, 7, 8},
                                scorer=sample_scorer({'key-1': .60, 'key-2': .59,
                                                      'key-5': .82, 'key-6': .81,
                                                      'key-9': .84, 'key-10': .83}))
    assert selected[0].group == 'small'


def test_missing_sound_evidence_defers_membership_change():
    rows = sample_rows(7)
    members = {'home': [0, 1, 2], 'target': [3, 4, 5, 6]}
    checked = check_placement(rows, 0, 'home', Placement('target', .60, .80, 2),
                              members, {5, 6},
                              scorer=sample_scorer({'key-1': .64, 'key-2': .63,
                                                    'key-3': .85}))
    assert not checked.accepted
    assert checked.reason == 'destination-evidence'


def test_small_group_uses_known_home_links_when_no_holdout_peers_exist():
    rows = sample_rows(6)
    members = {'home': [0, 1], 'target': [2, 3, 4, 5]}
    strengths = {'key-4': .84, 'key-5': .81}
    proposal = Placement('target', .69, .78, 2)
    checked = check_placement(rows, 0, 'home', proposal, members, {1, 2, 3},
                              scorer=sample_scorer(strengths))
    assert checked.accepted
    assert checked.current_fit == .69
    assert checked.destination_artists == 2

    weak = check_placement(rows, 0, 'home', proposal, members, {1, 2, 3},
                           scorer=sample_scorer({'key-4': .70, 'key-5': .69}))
    assert not weak.accepted


def test_unprepared_members_do_not_block_a_supported_small_group_move():
    rows = sample_rows(6)
    checked = check_placement(rows, 0, 'home', Placement('target', .69, .78, 2),
                              {'home': [0, 1, 999], 'target': [2, 3, 4, 5, 1000]},
                              {1, 2, 3},
                              scorer=sample_scorer({'key-4': .84, 'key-5': .81}))
    assert checked.accepted
    assert checked.current_fit == .69
    assert checked.destination_artists == 2


def test_group_comparison_scores_no_more_than_one_bounded_sample():
    rows = sample_rows(101)
    seen = []

    def score(_source, other):
        seen.append(other.sound.key)
        return LikenessScore(.8, 1., ('independent_sound',))

    checked = check_placement(rows, 0, None, Placement('target', 0., .8, 2),
                              {'target': list(range(1, 101))}, (), scorer=score)
    assert checked.accepted
    assert len(seen) == 32


def test_later_visit_explores_other_members_without_rescoring_first_window():
    rows = sample_rows(101)
    seen = []

    def score(_source, other):
        seen.append(other.sound.key)
        return LikenessScore(.8, 1., ('independent_sound',))

    for cursor in (0, 1):
        checked = check_placement(rows, 0, None, Placement('target', 0., .8, 2),
                                  {'target': list(range(1, 101))}, (),
                                  cursor=cursor, scorer=score)
        assert checked.accepted
    assert len(seen) == 64
    assert len(set(seen)) == 64


def test_sample_cursor_is_stable_when_database_returns_members_in_another_order():
    rows = sample_rows(101)
    selected = []

    def score(_source, other):
        selected.append(other.sound.key)
        return LikenessScore(.8, 1., ('independent_sound',))

    for members in (list(range(1, 101)), list(reversed(range(1, 101)))):
        check_placement(rows, 0, None, Placement('target', 0., .8, 2),
                        {'target': members}, (), cursor=2, scorer=score)
    assert selected[:32] == selected[32:]
