"""Current group names stay meaningful and distinct when membership changes."""
from types import SimpleNamespace

from yt_playlist.rec import group_names, group_similarity


def _evidence(key, genre='house', family='electronic'):
    dimensions = len(group_similarity.DIMENSIONS)
    return SimpleNamespace(sound=group_similarity.Recording(
        key, genre, family, None, (0,) * dimensions,
        (0,) * dimensions, 'test'))


def test_flat_groups_replace_numbered_names_with_current_musical_cues():
    evidence = [_evidence(key) for key in 'abcdef']
    membership = dict(zip('abcdef', (1, 1, 2, 2, 3, 3), strict=True))
    definitions = [
        {'id': 1, 'group_id': 'first', 'name': 'house', 'rep_keys': ['a', 'b']},
        {'id': 2, 'group_id': 'second', 'name': 'house 2', 'rep_keys': ['c', 'd']},
        {'id': 3, 'group_id': 'third', 'name': 'house 3', 'rep_keys': ['e', 'f']},
    ]
    metadata = {key: {'title': f'Song {key}', 'artist': f'Artist {artist}'}
                for key, artist in zip('abcdef', 'AABBCC', strict=True)}

    refreshed = group_names.refreshed_live(evidence, membership, definitions, metadata=metadata)
    assert [refreshed[index]['name'] for index in (1, 2, 3)] == [
        'house', 'house (Artist B)', 'house (Artist C)']
    assert all(group['display'] for group in refreshed.values())
    assert len({group['name'].casefold() for group in refreshed.values()}) == 3

    membership['c'] = 1
    moved = group_names.refreshed_live(evidence, membership, definitions, metadata=metadata)
    assert moved[2]['rep_keys'] == ['d']
    assert moved[2]['name'] != moved[1]['name']


def test_missing_genres_keep_specific_names_until_current_evidence_can_replace_them():
    evidence = [_evidence(key, '', '') for key in 'abcd']
    membership = dict.fromkeys('abcd', 1)
    definitions = [{'id': 1, 'group_id': 'first', 'name': 'goa trance',
                    'base': 'goa trance', 'rep_keys': ['a', 'b']}]
    metadata = {key: {'artist': f'Artist {key}', 'title': f'Song {key}'} for key in 'abcd'}

    missing = group_names.refreshed_live(evidence, membership, definitions, metadata=metadata)
    assert missing[1]['name'] == 'goa trance'
    assert missing[1]['rep_keys'][:2] == ['a', 'b']

    recovered = [_evidence(key, 'techno', 'electronic') for key in 'abcd']
    renamed = group_names.refreshed_live(recovered, membership, definitions, metadata=metadata)
    assert renamed[1]['name'] == 'techno'


def test_sparse_genres_use_member_artists_without_inventing_a_style_or_song_title():
    evidence = [_evidence('a', 'ambient', 'ambient')]
    evidence.extend(_evidence(key, '', '') for key in 'bcd')
    membership = dict.fromkeys('abcd', 1)
    definitions = [{'id': 1, 'group_id': 'first', 'name': 'Mixed styles',
                    'rep_keys': ['a', 'b']}]
    metadata = {key: {'artist': f'Artist {key}', 'title': f'Song {key}'} for key in 'abcd'}
    description = group_names.name_groups(
        {'nodes': [{'index': 0, 'parent': None, 'leaf': True,
                    'group_id': 'first', 'rows': list(range(4))}]},
        [row.sound for row in evidence], previous=definitions, metadata=metadata)[0]
    assert group_names.distinct_name(description, list('abcd'), metadata=metadata) is None
    assert group_names.refreshed_live(evidence, membership, definitions,
                                     metadata=metadata)[1]['name'] == 'Music like Artist a & Artist b'

    assert group_names.distinct_name(description, list('abcd'), metadata={}) is None

    for key in 'abc':
        metadata[key]['artist'] = 'Artist a'
    assert group_names.refreshed_live(evidence, membership, definitions,
                                     metadata=metadata)[1]['name'] == 'Music like Artist a'


def test_two_styles_in_one_family_do_not_displace_the_supported_family_name():
    evidence = [_evidence(key, genre, family).sound for key, genre, family in (
        ('a', 'dance', 'electro-synth'), ('b', 'dance', 'electro-synth'),
        ('c', 'electronic', 'electro-synth'), ('d', 'electronic', 'electro-synth'),
        ('e', 'ambient', 'ambient'))]
    names = group_names.name_groups({'nodes': [{'index': 0, 'parent': None, 'leaf': True,
        'rows': list(range(5))}]}, evidence)
    assert names[0]['base'] == 'Electronic & Synth'


def test_two_recording_group_can_use_both_actual_artists_as_its_cue():
    evidence = [_evidence('a', '', ''), _evidence('b', '', '')]
    membership = {'a': 1, 'b': 1}
    definitions = [{'id': 1, 'group_id': 'first', 'name': 'Mixed styles', 'rep_keys': ['a', 'b']}]
    metadata = {'a': {'artist': 'Soft Kill'}, 'b': {'artist': 'Boy Harsher'}}
    refreshed = group_names.refreshed_live(evidence, membership, definitions, metadata=metadata)
    assert refreshed[1]['name'] == 'Music like Soft Kill & Boy Harsher'


def test_live_names_release_a_supported_label_instead_of_retaining_a_song_title():
    evidence = [_evidence(key, 'rock', 'rock-classic') for key in 'abcde']
    membership = dict(zip('abcde', (1, 2, 2, 3, 3), strict=True))
    definitions = [
        {'id': 1, 'group_id': 'first', 'name': 'rock', 'base': 'rock', 'rep_keys': ['a']},
        {'id': 2, 'group_id': 'second', 'name': 'rock (Old song)', 'base': 'rock', 'rep_keys': ['b', 'c']},
        {'id': 3, 'group_id': 'third', 'name': 'rock (Artist B)', 'base': 'rock', 'rep_keys': ['d', 'e']},
    ]
    metadata = {key: {'title': 'Old song' if key == 'b' else f'Song {key}', 'artist': f'Artist {artist}'}
                for key, artist in zip('abcde', 'ABBBB', strict=True)}

    refreshed = group_names.refreshed_live(evidence, membership, definitions, metadata=metadata)
    assert [refreshed[index]['name'] for index in (1, 2, 3)] == [
        'rock (Artist A)', 'rock', 'rock (Artist B)']
    assert refreshed[2]['rep_keys'] == ['b', 'c']
    assert membership == dict(zip('abcde', (1, 2, 2, 3, 3), strict=True))
    updated = [{**group, **refreshed[group['id']]} for group in definitions]
    repeated = group_names.refreshed_live(evidence, membership, updated, metadata=metadata)
    assert repeated == refreshed


def test_live_name_reassignment_respects_reserved_names_and_uses_a_real_artist_pair():
    evidence = [_evidence(key, 'rock', 'rock-classic') for key in 'abcdef']
    membership = dict.fromkeys('abcde', 1) | {'f': 2}
    definitions = [
        {'id': 1, 'group_id': 'first', 'name': 'rock (Artist A)', 'base': 'rock', 'rep_keys': ['a']},
        {'id': 2, 'group_id': 'second', 'name': 'rock (Old song)', 'base': 'rock', 'rep_keys': ['f']},
    ]
    metadata = {key: {'title': 'Old song', 'artist': f'Artist {artist}'}
                for key, artist in zip('abcdef', 'AAABBA', strict=True)}
    refreshed = group_names.refreshed_live(evidence, membership, definitions,
        metadata=metadata, reserved=('ROCK',))
    assert [refreshed[index]['name'] for index in (1, 2)] == [
        'rock (Artist A & Artist B)', 'rock (Artist A)']
    assert len({group['name'].casefold() for group in refreshed.values()} | {'rock'}) == 3

    unchanged = group_names.refreshed_live(evidence, membership, definitions,
        metadata=metadata, reserved=('ROCK', 'rock (Artist A & Artist B)'))
    assert [unchanged[index]['name'] for index in (1, 2)] == [group['name'] for group in definitions]


def test_collision_repair_keeps_useful_prior_names_instead_of_spending_their_alternatives():
    evidence = [_evidence(key, 'electronic', 'electro-synth') for key in 'abcdefg']
    membership = dict(zip('abcdefg', (1, 2, 2, 2, 3, 3, 4), strict=True))
    definitions = [
        {'id': 1, 'group_id': 'first', 'name': 'electronic', 'base': 'electronic', 'rep_keys': ['a']},
        {'id': 2, 'group_id': 'second', 'name': 'Electronic & Synth (Artist B)',
         'base': 'Electronic & Synth', 'rep_keys': ['b']},
        {'id': 3, 'group_id': 'third', 'name': 'electronic (Old song)',
         'base': 'electronic', 'rep_keys': ['e']},
        {'id': 4, 'group_id': 'fourth', 'name': 'electronic (Artist B)',
         'base': 'electronic', 'rep_keys': ['g']},
    ]
    metadata = {key: {'title': 'Old song', 'artist': f'Artist {artist}'}
                for key, artist in zip('abcdefg', 'ABBBBBB', strict=True)}
    refreshed = group_names.refreshed_live(evidence, membership, definitions, metadata=metadata)
    assert [refreshed[index]['name'] for index in (1, 2, 3, 4)] == [
        'electronic (Artist A)', 'Electronic & Synth (Artist B)', 'electronic', 'electronic (Artist B)']
