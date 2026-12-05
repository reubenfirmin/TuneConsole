from dataclasses import replace

import pytest

from yt_playlist.rec import group_similarity as likeness
from yt_playlist.rec import vibe_score_versions


def track(key, genre='House', *, year=None, value=None):
    sound = likeness.recording(key, {'genre': genre, 'year': year})
    if value is not None:
        sound = replace(sound, values=(value,) * len(likeness.DIMENSIONS),
                        support=(1.,) * len(likeness.DIMENSIONS))
    return likeness.likeness_recording(sound)


def test_sparse_style_is_a_low_support_proposal_and_only_identity_is_perfect():
    first, second = track('a'), track('b')
    sparse = likeness.likeness_pair(first, second)
    assert sparse.score == pytest.approx(.6)
    assert sparse.support == pytest.approx(.25)
    assert sparse.evidence == ('recognized_style',)
    assert likeness.likeness_pair(first, first).score == 1
    duplicate_facts = likeness.likeness_pair(track('a', value=.5), track('b', value=.5))
    assert duplicate_facts.score < 1


def test_supported_sound_can_cross_style_and_can_refute_same_style():
    cross = likeness.likeness_pair(track('house', 'House', value=.5),
                                  track('jazz', 'Jazz', value=.5))
    sparse = likeness.likeness_pair(track('first'), track('second'))
    conflict = likeness.likeness_pair(track('low', value=0), track('high', value=1))
    assert cross.score > sparse.score > conflict.score
    assert cross.support > sparse.support
    assert 'independent_sound' in cross.evidence


def test_related_metadata_contributes_one_context_vote():
    first = likeness.likeness_recording(track('a').sound, artist=1, albums=(10,), playlists=(20,))
    second = likeness.likeness_recording(track('b').sound, artist=1, albums=(10,), playlists=(20,))
    same_release = likeness.likeness_recording(track('c').sound, artist=1, albums=(10,))
    compilation = likeness.likeness_recording(track('d').sound, artist=2, albums=(10,))
    overlap = likeness.likeness_pair(first, second)
    album = likeness.likeness_pair(first, same_release)
    assert overlap.support == pytest.approx(.6)
    assert album.support == pytest.approx(.6)
    assert overlap.score == pytest.approx(album.score)
    assert likeness.likeness_pair(first, compilation).score < album.score
    assert {'artist', 'album', 'playlist'} <= set(overlap.evidence)


def test_measured_vibes_enter_audio_channel_across_stamps():
    stamp = vibe_score_versions.serving_prefix() + 'measurement'
    accepted = {'Cruise': {'score': .8, 'support': .8, 'source': 'audio_measurement',
                           'inputs_version': stamp}}
    inferred = {'Cruise': {'score': .9, 'support': 1, 'source': 'artist',
                           'inputs_version': stamp}}
    stale = {'Cruise': {'score': .9, 'support': 1, 'source': 'audio_measurement',
                        'inputs_version': 'old-measurement'}}
    first = likeness.likeness_recording(track('a', genre='').sound, vibe_fits=accepted)
    second = likeness.likeness_recording(track('b', genre='').sound, vibe_fits=accepted)
    assert likeness.likeness_pair(first, second).score == pytest.approx(.8)
    assert likeness.likeness_pair(first, likeness.likeness_recording(
        track('c', genre='').sound, vibe_fits=inferred)).support == 0
    assert likeness.likeness_pair(first, likeness.likeness_recording(
        track('d', genre='').sound, vibe_fits=stale)).support > 0


def test_older_independent_sound_contributes_to_likeness_without_inherited_sound():
    profile = {'version': 'older-profile', 'dimensions': {
        'intensity': {'value': .6, 'support': .8, 'kind': 'audio'}}}
    current = {'version': 'current-profile', 'dimensions': {
        'intensity': {'value': .6, 'support': .8, 'kind': 'audio'}}}
    inherited = {'version': 'older-profile', 'dimensions': {
        'intensity': {'value': .6, 'support': .8, 'kind': 'inherited'}}}
    older = likeness.recording('older', {}, profile)
    newer = likeness.recording('newer', {}, current)
    assert older.support[0] == pytest.approx(.8)
    assert 'independent_sound' in likeness.likeness_pair(
        likeness.likeness_recording(older), likeness.likeness_recording(newer)).evidence
    assert likeness.recording('inherited', {}, inherited).support[0] == 0


def test_era_only_refines_and_pair_batches_are_bounded():
    dated = likeness.likeness_pair(track('a', year='1980'), track('b', year='2020'))
    undated = likeness.likeness_pair(track('a'), track('b'))
    assert dated.score == pytest.approx(undated.score - .05)
    assert dated.support == undated.support
    assert likeness.likeness_pair(track('x', genre='', year='1980'),
                                 track('y', genre='', year='2020')).support == 0
    rows = [track('a'), track('b')]
    assert likeness.likeness_pairs(rows, 0, [1])[0] == undated
    with pytest.raises(ValueError, match='512'):
        likeness.likeness_pairs(rows, 0, [1] * 513)
