"""Balance first, using musical fit to arrange two substantial group halves."""
from yt_playlist.rec import group_fission, group_similarity


def _row(key, artist):
    dimensions = len(group_similarity.DIMENSIONS)
    sound = group_similarity.Recording(
        key, 'house', 'electronic', None,
        (.5,) + (0,) * (dimensions - 1),
        (1,) + (0,) * (dimensions - 1), 'test')
    return group_similarity.likeness_recording(sound, artist=artist)


def _score(value):
    return group_similarity.LikenessScore(value, 1., ('independent_sound',))


def test_oversized_group_splits_into_balanced_musical_regions():
    rows = [_row(str(place), place + 1) for place in range(48)]
    calls = []

    def scorer(left, right):
        calls.append((left, right))
        return _score(.8 if (rows.index(left) < 24) == (rows.index(right) < 24) else .3)

    proposal = group_fission.propose(rows, 0, 7, {7: tuple(range(48))}, scorer=scorer)
    assert proposal is not None
    assert set(proposal.positions) == set(range(24))
    assert len(calls) < 2 * len(rows)
    opposite = group_fission.propose(rows, 24, 7, {7: tuple(range(48))}, scorer=scorer)
    assert set(opposite.positions) == set(range(24, 48))


def test_split_keeps_both_halves_useful_and_avoids_overlapping_changes():
    rows = [_row(str(place), place + 1) for place in range(25)]
    proposal = group_fission.propose(rows, 0, 7, {7: tuple(range(25))})
    assert len(proposal.positions) == 12
    assert len(rows) - len(proposal.positions) == 13
    assert group_fission.propose(rows, 0, 7, {7: tuple(range(23))}) is None
    assert group_fission.propose(rows, 0, 7, {7: tuple(range(25))}, occupied={2}) is None
    assert group_fission.propose(rows, 0, None, {}) is None


def test_missing_measurements_for_one_member_do_not_block_balance():
    rows = [_row(str(place), None) for place in range(24)]

    def scorer(left, right):
        a, b = rows.index(left), rows.index(right)
        if 11 in (a, b):
            return group_similarity.LikenessScore(0., 0., ())
        return _score(.8 if (a < 12) == (b < 12) else .3)

    proposal = group_fission.propose(rows, 0, 7, {7: tuple(range(24))}, scorer=scorer)
    assert proposal is not None
    assert set(proposal.positions) == set(range(12))


def test_artist_metadata_alone_can_balance_a_group_without_audio():
    rows = [_row(str(place), 1) for place in range(24)]
    scorer = lambda _left, _right: group_similarity.LikenessScore(.68, .25, ('artist',))
    assert len(group_fission.propose(rows, 0, 7, {7: tuple(range(24))},
                                     scorer=scorer).positions) == 12
    no_evidence = lambda _left, _right: group_similarity.LikenessScore(0., 0., ())
    assert group_fission.propose(rows, 0, 7, {7: tuple(range(24))},
                                 scorer=no_evidence) is None


def test_new_group_description_has_a_distinct_current_name():
    rows = [_row(key, place + 1) for place, key in enumerate('abcd')]
    proposal = group_fission.Fission(7, (0, 1, 2, 3))
    metadata = {key: {'artist': f'Artist {key}', 'title': f'Song {key}'} for key in 'abcd'}
    # One artist or song among four does not describe the new cohort.
    assert group_fission.description(rows, proposal, metadata=metadata,
                                     existing_names={'house'}) is None
    for key in 'abc':
        metadata[key]['artist'] = 'Artist a'
    named = group_fission.description(rows, proposal, metadata=metadata, existing_names={'house'})
    assert named['name'] == 'house (Artist a)'
    assert named['rep_keys'] == list('abcd')
    assert group_fission.description(rows, proposal, existing_names={'house'}) is None


def test_large_cohort_can_use_member_artists_for_a_distinct_description():
    rows = [_row(key, place + 1) for place, key in enumerate('abcdefghijkl')]
    proposal = group_fission.Fission(7, tuple(range(12)))
    metadata = {key: {'artist': f'Artist {key}'} for key in 'abcdefghijkl'}
    named = group_fission.description(rows, proposal, metadata=metadata,
                                     existing_names={'house'})
    assert named['name'] == 'house (Artist a & Artist b)'
    second = group_fission.description(
        rows, proposal, metadata=metadata,
        existing_names={'house', 'house (Artist a & Artist b)'})
    assert second['name'] == 'house (Artist a & Artist c)'
