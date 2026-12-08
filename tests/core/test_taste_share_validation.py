"""The portable share contract must cover values used by guest consumers."""
import pytest

from tests.web.test_taste_share import profile
from yt_playlist.library.taste_share import GuestProfile, decode_profile, encode_profile


@pytest.mark.parametrize(('path', 'value'), [
    (('version_groups', 'one'), 17),
    (('version_groups', 'one'), 'work:one'),
    (('version_groups', 'one'), [None]),
    (('version_groups', 'one'), [['work:one']]),
    (('vibes', 'one'), []),
    (('vibes', 'one'), None),
    (('vibes', 'one'), {'relax': '0.8'}),
    (('vibes', 'one'), {'relax': None}),
    (('vibes', 'one'), {'relax': True}),
    (('vibes', 'one'), {'relax': 10 ** 400}),
    (('catalog', 0, 'artist_ids'), 17),
    (('catalog', 0, 'artist_ids'), 'artist:one'),
    (('catalog', 0, 'artist_ids'), [None]),
    (('catalog', 0, 'artist_ids'), [{'id': 'one'}]),
    (('catalog', 0, 'artist_ids'), None),
    (('taste', 'muted_artists'), [None]),
    (('taste', 'muted_artists'), [17]),
    (('taste', 'suppressed_keys'), [[]]),
    (('taste', 'suppressed_keys'), [{}]),
    (('taste', 'weights'), {'genre:rock': True}),
    (('taste', 'weights'), {'genre:rock': 10 ** 400}),
    (('taste', 'axis_weight_cap'), True),
    (('taste', 'axis_weight_cap'), 10 ** 400),
    (('groups', 'allocation'), {'one': True}),
    (('groups', 'allocation'), {'one': 10 ** 400}),
    (('vectors', 'cooccurrence', 'rows'), [[True, 0], [0, 1]]),
    (('vectors', 'cooccurrence', 'rows'), [[10 ** 400, 0], [0, 1]]),
    (('taste', 'cooccurrence', 'weights'), [True]),
    (('taste', 'cooccurrence', 'weights'), [10 ** 400]),
    (('albums', 0, 'browse'), []),
    (('albums', 0, 'artist'), ['A']),
    (('catalog', 0, 'album'), ['A release']),
    (('catalog', 0, 'thumbnail'), {'url': 'https://example.test/cover.jpg'}),
    (('playlists', 0, 'tracks', 0, 'artist_ids'), 17),
    (('liked_songs', 0, 'artist_ids'), [None]),
    (('catalog', 0, 'guest_radio'), {'session': 'sender-session', 'occurrence': '1'}),
    (('playlists', 0, 'tracks', 0, 'guest_radio'), ['sender-session']),
])
def test_decode_rejects_values_that_guest_consumers_cannot_use(path, value):
    shared = profile()
    target = shared
    for component in path[:-1]:
        target = target[component]
    target[path[-1]] = value
    with pytest.raises(ValueError):
        decode_profile(encode_profile(shared))


def test_valid_share_with_all_ranking_evidence_can_make_mix_and_radio():
    shared = profile()
    shared['catalog'][0]['artist_ids'] = ['artist:a']
    shared['catalog'][1]['artist_ids'] = ['artist:b']
    shared['version_groups'] = {'one': ['work:one'], 'two': ['work:two']}
    shared['vibes'] = {'one': {'relax': .8}, 'two': {'relax': .2}}
    shared['groups'] = {'members': {'one': 'first', 'two': 'second'},
                        'names': {'first': 'First', 'second': 'Second'},
                        'allocation': {'first': .6, 'second': .4}}
    shared['vectors']['artist_cooccurrence'] = {
        'keys': ['artist:a', 'artist:b'], 'rows': [[1, 0], [0, 1]]}
    shared['taste']['muted_artists'] = ['An unrelated artist']
    shared['taste']['suppressed_keys'] = ['an-unrelated-recording']
    restored = decode_profile(encode_profile(shared))
    assert restored == shared
    guest = GuestProfile(restored, vibe='relax')
    assert {song['key'] for song in guest.ranked()} == {'one', 'two'}
    assert {song['key'] for song in guest.radio_rows()} == {'one', 'two'}
