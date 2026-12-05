"""First membership uses partial evidence without weakening established moves."""
from dataclasses import replace

from yt_playlist.rec import group_assignment, group_similarity


def row(key, artist):
    dimensions = len(group_similarity.DIMENSIONS)
    sound = group_similarity.Recording(key, 'house', 'electronic', None,
                                      (0,) * dimensions, (0,) * dimensions, 'test')
    return group_similarity.likeness_recording(sound, artist=artist)


def link(strength, support=1.):
    return group_similarity.LikenessScore(strength, support, ('artist',))


def test_one_metadata_neighbor_assigns_without_audio_or_multiple_artists():
    rows = [row('a', 1), row('b', 1)]
    assigned, formed = group_assignment.plan(rows, [0], {'b': 7},
        lambda _source: {1: link(.2, .1)}, sizes={7: 20})
    assert assigned == {0: 7}
    assert formed == []


def test_strongest_supported_route_wins_over_first_seen_or_larger_raw_score():
    rows = [row(key, number) for number, key in enumerate('abcd')]
    links = {0: {1: link(.9, .1), 2: link(.6)}, 1: {0: link(.9, .1), 3: link(.8)}}
    assigned, formed = group_assignment.plan(rows, [0, 1], {'c': 7, 'd': 8},
        lambda source: links[source], sizes={7: 100, 8: 1})
    assert assigned == {0: 7, 1: 8}
    assert formed == []


def test_neighbor_route_can_place_an_unassigned_peer_in_the_same_batch():
    rows = [row(key, 1) for key in 'abc']
    assigned, formed = group_assignment.plan(rows, [0, 1], {'c': 7},
        lambda source: {0: {1: link(.5)}, 1: {2: link(.7)}}[source], sizes={7: 20})
    assert assigned == {1: 7, 0: 7}
    assert formed == []


def test_cold_start_forms_supported_component_and_waits_on_unknown_song():
    rows = [row('a', 1), row('b', 1), row('c', 2)]
    assigned, formed = group_assignment.plan(rows, [0, 1, 2], {},
        lambda source: {0: {1: link(.5)}, 1: {}, 2: {}}[source], sizes={},
        metadata={'a': {'artist': 'First'}, 'b': {'artist': 'First'}, 'c': {'artist': 'Other'}},
        existing_names={'Electronic & Synth'})
    assert assigned == {}
    assert [keys for keys, _description in formed] == [('a', 'b')]


def test_missing_evidence_waits_instead_of_joining_a_group():
    unknown = row('a', None)
    unknown = replace(unknown, sound=replace(unknown.sound, genre=None, family=None))
    assigned, formed = group_assignment.plan([unknown, row('b', 1)], [0], {'b': 7},
        lambda _source: {1: link(.9, 0.)}, sizes={7: 20})
    assert assigned == {}
    assert formed == []


def test_supported_zero_score_cannot_assign_a_group():
    unknown = row('a', 1)
    unknown = replace(unknown, sound=replace(unknown.sound, genre=None, family=None))
    assigned, formed = group_assignment.plan([unknown, row('b', 2)], [0], {'b': 7},
        lambda _source: {1: link(0., .25)}, sizes={7: 20})
    assert assigned == {}
    assert formed == []


def test_existing_members_and_unselected_peers_are_not_reassigned():
    rows = [row(key, 1) for key in 'abc']
    assigned, formed = group_assignment.plan(rows, [0, 1], {'a': 7},
        lambda _source: {2: link(.5)}, sizes={7: 20}, metadata={'b': {'artist': 'First'}})
    assert assigned == {1: 7}
    assert formed == []


def test_disconnected_song_chooses_best_existing_group_even_without_graph_link():
    rows = [row(key, place) for place, key in enumerate('abc')]
    scores = {1: .2, 2: .8}
    scorer = lambda _source, peer: link(scores[rows.index(peer)])
    assigned, formed = group_assignment.plan(rows, [0], {'b': 7, 'c': 8},
        lambda _source: {}, sizes={7: 2, 8: 10}, scorer=scorer)
    assert assigned == {0: 8}
    assert formed == []


def test_evidence_empty_song_never_joins_smallest_existing_group():
    unknown = row('a', None)
    unknown = replace(unknown, sound=replace(unknown.sound, genre=None, family=None))
    rows = [unknown, row('b', 1), row('c', 2)]
    assigned, formed = group_assignment.plan(rows, [0], {'b': 7, 'c': 8},
        lambda _source: {}, sizes={7: 20, 8: 2})
    assert assigned == {}
    assert formed == []


def test_title_only_song_does_not_acquire_an_unrelated_musical_group():
    unknown = row('a', None)
    unknown = replace(unknown, sound=replace(unknown.sound, genre=None, family=None))
    rows = [unknown, row('b', 1), row('c', 2)]
    assigned, formed = group_assignment.plan(rows, [0], {'b': 7, 'c': 8},
                                              lambda _source: {}, sizes={7: 20, 8: 2})
    assert assigned == {}
    assert formed == []
