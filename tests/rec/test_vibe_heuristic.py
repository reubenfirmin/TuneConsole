"""Artist evidence gets more reliable with quantity and less with disagreement."""

import pytest

from yt_playlist.rec.vibe_heuristic import EvidenceIndex


def row(recording, score, *, artists=(1,), genre='ambient', support=1.0, album=None):
    return {'recording': recording, 'measurement': recording + 1000,
            'score': score, 'support': support, 'artists': list(artists),
            'genre': genre, 'album': album}


def test_recipe_weights_excerpts_collaborations_subgenre_and_album():
    training = [row(1, .8, artists=(1, 2), album='a'),
                row(2, .2, artists=(1,), genre='rock', support=1 / 3),
                row(3, .4, artists=(3,))]
    actual = EvidenceIndex(training).predict([1, 2], 'ambient', album='a',
                                             recording=4)
    # First song: same album and both artists. Second: one shared artist,
    # another subgenre, and one of the three excerpts. Third is unrelated.
    weights = (1.25, .5 * .7 / 3)
    expected = (weights[0] * .8 + weights[1] * .2) / sum(weights)
    assert actual['score'] == pytest.approx(expected)
    assert actual['recordings'] == 2
    assert actual['inputs'] == {1: 1001, 2: 1002}
    assert actual['source'] == 'artist_genre'


def test_ten_agreeing_songs_have_more_confidence_than_one_or_ten_conflicting_songs():
    other = [row(100 + index, .5, artists=(3,)) for index in range(10)]
    one = EvidenceIndex([*other, row(1, .8)]).predict([1], 'ambient')
    ten = EvidenceIndex([*other, *(row(index, .8) for index in range(1, 11))]).predict([1], 'ambient')
    mixed = EvidenceIndex([*other, *(row(index, .8 if index <= 5 else .2)
                                   for index in range(1, 11))]).predict([1], 'ambient')
    assert ten['support'] == mixed['support']
    assert ten['confidence'] > one['confidence']
    assert mixed['confidence'] < ten['confidence']
    assert ten['score'] == pytest.approx(one['score'])
    assert one['score'] == pytest.approx(.8)
    assert mixed['score'] == pytest.approx(.5)
    assert mixed['variance'] > ten['variance']


def test_shpongle_subgenre_evidence_has_more_confidence_than_artist_only_evidence():
    rows = [row(i, .9, genre='psybient') for i in range(1, 11)]
    index = EvidenceIndex(rows)
    specific = index.predict([1], 'psybient')
    artist_only = index.predict([1], 'psytrance')
    assert specific['score'] == pytest.approx(artist_only['score'])
    assert specific['confidence'] > artist_only['confidence']
    assert specific['confidence'] == pytest.approx(10 / 12)


def test_conflicting_vibes_reduce_confidence_even_for_exact_subgenre():
    same = EvidenceIndex([row(i, 1.) for i in range(1, 5)]).predict([1], 'ambient')
    conflicting = EvidenceIndex([row(i, float(i % 2)) for i in range(1, 5)]).predict([1], 'ambient')
    assert same['confidence'] > 0
    assert conflicting['support'] > 0
    assert conflicting['confidence'] == 0


def test_excerpts_and_artist_overlap_limit_evidence_but_duplicates_do_not_add_it():
    original = row(1, .8, artists=(1, 2))
    index = EvidenceIndex([original])
    duplicate = EvidenceIndex([original, original])
    both = index.predict([1, 2], 'ambient')
    assert duplicate.predict([1, 2], 'ambient') == both
    assert index.predict([1], 'ambient')['confidence'] < both['confidence']
    excerpt = EvidenceIndex([row(1, .8, support=1 / 3)]).predict([1], 'ambient')
    full = EvidenceIndex([row(1, .8)]).predict([1], 'ambient')
    assert excerpt['confidence'] < full['confidence']
    assert both['recordings'] == 1


def test_missing_evidence_does_not_invent_confidence_and_song_never_teaches_itself():
    assert EvidenceIndex([]).predict([1], 'ambient') is None
    assert EvidenceIndex([row(1, .8, support=0)]).predict([1], 'ambient') is None
    index = EvidenceIndex([row(1, .8)])
    assert index.predict([2], 'ambient') is None
    assert index.predict([1], 'ambient', recording=1) is None


def test_firestarter_artist_mean_is_not_lowered_by_unrelated_catalog_evidence():
    measured = [row(7309, .6722164830043467, artists=(577,), album=2185),
                row(7318, .7398066573910659, artists=(577, 2), album=2185),
                row(14559, .6069112054372119, artists=(577,), album=1)]
    # Target credits are Prodigy and Alvin Risk; only Prodigy supplies evidence.
    expected = (.4375 * measured[0]['score'] + .4375 * measured[1]['score']
                + .35 * measured[2]['score']) / 1.225
    result = EvidenceIndex(measured).predict([577, 11347], None, album=2185, recording=7317)
    assert result['score'] == pytest.approx(expected)
    assert result['score'] == pytest.approx(.6776971802661365)
    assert result['confidence'] == pytest.approx(.37556022945423667)
    unrelated = [row(20000 + i, 0., artists=(9999,)) for i in range(20)]
    assert EvidenceIndex([*measured, *unrelated]).predict(
        [577, 11347], None, album=2185, recording=7317) == result
