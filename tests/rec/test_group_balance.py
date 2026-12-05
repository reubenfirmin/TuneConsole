"""Both size tails get work even when their musical inputs have not changed."""
from yt_playlist.rec import group_balance


def test_both_tails_get_capacity_and_large_groups_get_distinct_anchors():
    keys = [f'{place:03}' for place in range(53)]
    library = {key: (place, None) for place, key in enumerate(keys)}
    memberships = dict(zip(keys, [1] * 25 + [2] * 25 + [3, 4, 4]))
    sizes = {1: 400, 2: 200, 3: 1, 4: 2}
    states = {place: (memberships[key], b'unchanged', 0) for place, key in enumerate(keys)}
    large, small = group_balance.candidates(keys, library, memberships, states.get, sizes, set(), 3)
    assert large[:2] == [0, 25]
    assert small == [50, 51, 52]
    for place in large + small:
        states[place] = (states[place][0], b'unchanged', 1)
    following_large, _following_small = group_balance.candidates(
        keys, library, memberships, states.get, sizes, set(), 3)
    assert following_large[:2] == [2, 26]


def test_split_seeds_can_use_metadata_before_audio_measurements():
    keys = [f'{place:03}' for place in range(25)]
    library = {key: (place, None) for place, key in enumerate(keys)}
    groups = dict(zip(keys, [1] * 24 + [2]))
    large, _small = group_balance.candidates(keys, library, groups, lambda _id: None,
                                            {1: 100, 2: 1}, set(), 1)
    assert large == [0]


def test_pending_audio_cannot_become_a_balancing_seed():
    keys = [f'{place:03}' for place in range(27)]
    library = {key: (place, None) for place, key in enumerate(keys)}
    groups = dict(zip(keys, [1] * 25 + [2] * 2))
    large, small = group_balance.candidates(keys, library, groups, lambda _id: None,
                                           {1: 100, 2: 2}, {0, 25}, 1)
    assert large == [1]
    assert small == []


def test_incomplete_cohort_does_not_consume_join_capacity():
    keys = list('abcd')
    library = {key: (place, None) for place, key in enumerate(keys)}
    groups = dict(zip(keys, [1, 1, 2, 3]))
    states = lambda recording: (groups[keys[recording]], b'unchanged', 0 if recording < 2 else 5)
    _large, small = group_balance.candidates(
        keys, library, groups, states, {1: 3, 2: 1, 3: 1, 4: 20, 5: 30, 6: 40}, set(), 2)
    assert small == [2, 3]


def test_empty_groups_need_no_balancing():
    assert group_balance.candidates([], {}, {}, lambda _id: None, {1: 0}, set(), 32) == ([], [])


def test_small_cohort_chooses_best_medium_group_with_weak_relative_evidence():
    from yt_playlist.rec.group_similarity import LikenessScore

    rows = list(range(10))
    members = {1: [0, 1], 2: [2, 3, 4, 5], 3: [6, 7, 8, 9]}
    sizes = {1: 2, 2: 4, 3: 4}
    def likeness(_left, right):
        value = .4 if right in members[2] else .7
        return LikenessScore(value, .25, ('independent_sound',))
    links = lambda _source: {2: LikenessScore(.9, 1., ('artist',)),
                             6: LikenessScore(.8, 1., ('artist',))}
    assert group_balance.join(rows, 1, members, sizes, links, likeness,
                              available={0, 1}) == 3
    assert group_balance.join(rows, 1, members, sizes, links, likeness,
                              available={0}) is None


def test_unlinked_singleton_can_join_on_scored_evidence_and_respects_occupied_cohorts():
    from yt_playlist.rec.group_similarity import LikenessScore

    score = lambda _left, right: (LikenessScore(.4, .25, ('artist',))
                                  if right == 1 else LikenessScore(0., 0., ()))
    links = lambda _source: {}
    assert group_balance.join([0, 1, 2], 1, {1: [0], 2: [1], 3: [2]},
                              {1: 1, 2: 1, 3: 100}, links, score, available={0}) == 2
    assert group_balance.join([0, 1, 2], 1, {1: [0], 2: [1], 3: [2]},
                              {1: 1, 2: 1, 3: 100}, links, score,
                              available={0}, occupied={1, 2}) is None


def test_unrelated_groups_do_not_join_when_all_musical_evidence_is_absent():
    from yt_playlist.rec.group_similarity import LikenessScore

    no_evidence = lambda _left, _right: LikenessScore(0., 0., ())
    assert group_balance.join(
        [0, 1, 2], 1, {1: [0], 2: [1], 3: [2]},
        {1: 1, 2: 1, 3: 100}, lambda _source: {}, no_evidence,
        available={0},
    ) is None


def test_available_style_evidence_can_balance_groups_before_audio_arrives():
    from yt_playlist.rec.group_similarity import LikenessScore

    style_only = lambda _left, _right: LikenessScore(.6, .25, ('recognized_style',))
    assert group_balance.join(
        [0, 1, 2], 1, {1: [0], 2: [1], 3: [2]},
        {1: 1, 2: 1, 3: 100}, lambda _source: {}, style_only,
        available={0},
    ) == 2


def test_balance_can_trade_some_current_group_fit_for_a_supported_destination():
    from yt_playlist.rec.group_similarity import LikenessScore

    members = {1: [0, 1], 2: [2], 3: [3, 4, 5]}
    def score(left, right):
        strength = .8 if left in members[1] and right in members[1] else .3
        return LikenessScore(strength, 1., ('independent_sound',))
    assert group_balance.join(list(range(6)), 1, members, {1: 2, 2: 1, 3: 3},
                              lambda _source: {}, score, available={0, 1}) == 2


def test_destination_with_room_precedes_more_coherent_oversized_destination():
    from yt_playlist.rec.group_similarity import LikenessScore

    rows = list(range(11))
    members = {1: [0], 2: [1, 2], 3: list(range(3, 11))}
    sizes = {1: 1, 2: 2, 3: 8}
    score = lambda _left, right: LikenessScore(.8 if right in members[3] else .2,
                                               1., ('independent_sound',))
    links = lambda _source: {3: LikenessScore(.8, 1., ('independent_sound',))}
    assert group_balance.join(rows, 1, members, sizes, links, score,
                              available={0}) == 2


def test_unknown_member_does_not_veto_a_supported_cohort_join():
    from yt_playlist.rec.group_similarity import LikenessScore

    members = {1: [0, 1], 2: [2], 3: [3, 4, 5]}
    def score(left, _right):
        return (LikenessScore(.68, .25, ('artist',)) if left == 0
                else LikenessScore(0., 0., ()))
    assert group_balance.join(list(range(6)), 1, members, {1: 2, 2: 1, 3: 3},
                              lambda _source: {}, score, available={0, 1}) == 2
