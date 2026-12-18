"""Chill uses Relax and reliable negative evidence without excusing force."""
from random import Random

import pytest

from yt_playlist.rec import musical_character, radio_intensity


def song(key, *, energize=None, release=None, relax=None, confidence=1.):
    def fit(score):
        return dict(score=score, source='audio_measurement' if confidence == 1 else 'artist',
                    support=confidence, variance=0.)
    return {'key': key, 'musical': {'vibes': {
        'fits': {} if relax is None else {'relax': fit(relax)},
        'intensity_fits': {name: fit(value) for name, value in
                           (('energize', energize), ('release', release)) if value is not None}}}}


def selections(items):
    rng = Random(1933)
    return [radio_intensity.narrow(items, radio_intensity.preference(.1, position, rng=rng))[0]['key']
            for position in range(400)]


def test_relax_adds_positive_evidence_without_changing_raw_intensity():
    relaxed = song('relaxed', energize=.4, release=.1, relax=.85)
    other = song('other', energize=.4, release=.1, relax=.1)
    assert musical_character.intensity(relaxed) == musical_character.intensity(other) == .4
    assert musical_character.chill_evidence(relaxed) == pytest.approx(.725)
    assert musical_character.chill_evidence(other) == pytest.approx(.35)
    preference = radio_intensity.preference(.12, 1)
    assert radio_intensity.selection_value(relaxed, preference) < radio_intensity.selection_value(other, preference)
    choices = selections([relaxed, other])
    assert choices.count('relaxed') > choices.count('other') > 0


def test_point_nine_is_outside_the_window_and_weak_relax_counts_within_it():
    point_nine = song('Point 9', energize=.616719, release=.39, relax=.32, confidence=.26)
    for position in (1, 4):
        assert radio_intensity.narrow([point_nine], radio_intensity.preference(.12, position)) == []
    low_relax = song('low', energize=.33, relax=.32)
    high_relax = song('high', energize=.33, relax=.65)
    # Low activation used to mask either Relax score. Even at the tightest
    # setting these two tracks should now be in different preference bands.
    pref = radio_intensity.preference(0, 0)
    assert radio_intensity.band(radio_intensity.selection_value(low_relax, pref)) > radio_intensity.band(
        radio_intensity.selection_value(high_relax, pref))


def test_reliable_low_estimate_beats_the_same_low_score_with_weak_evidence():
    reliable = song('reliable', energize=.1, release=.1, confidence=.9)
    weak = song('weak', energize=.1, release=.1, confidence=.1)
    choices = selections([weak, reliable])
    assert choices.count('reliable') > choices.count('weak') > 0
    assert musical_character.intensity(reliable) == musical_character.intensity(weak) == .1


@pytest.mark.parametrize('axis', ['energize', 'release'])
@pytest.mark.parametrize('position', [0, 4, 14])  # Include minority lift slots.
def test_high_relax_cannot_cancel_a_strong_axis(axis, position):
    full_on = song('full-on', relax=1., **{axis: .9})
    calm = song('calm', energize=.25, release=.15, relax=.7)
    preference = radio_intensity.preference(.1, position, rng=Random(1933))
    assert not radio_intensity.allows(full_on, .1)
    assert radio_intensity.narrow([full_on, calm], preference) == [calm]


def test_relax_only_is_positive_evidence_and_missing_scores_are_not_zeroes():
    relaxed = song('relaxed', relax=.8)
    unknown = song('unknown')
    assert musical_character.intensity_evidence(relaxed) == (None, 0)
    assert radio_intensity.allows(relaxed, .1)
    assert not radio_intensity.allows(unknown, .1)
    assert radio_intensity.narrow([unknown, relaxed], radio_intensity.preference(.1, 0)) == [relaxed]


@pytest.mark.parametrize('change', [{'source': 'genre'}, {'source': 'acousticbrainz'},
                                   {'support': 0}, {'support': None}])
def test_relax_uses_the_same_supported_sources_and_evidence_as_activation(change):
    relaxed = song('relaxed', relax=.8)
    relaxed['musical']['vibes']['fits']['relax'].update(change)
    assert musical_character.chill_evidence(relaxed) is None
    assert not radio_intensity.allows(relaxed, .1)


def test_uncertain_or_conflicting_low_predictions_do_not_gain_false_certainty():
    weak = song('weak', energize=.1, release=.2, confidence=.1)
    weak['musical']['vibes']['intensity_fits']['release']['variance'] = .25
    assert musical_character.chill_evidence(weak) == 0
    weak['musical']['vibes']['intensity_fits']['release']['variance'] = None
    assert musical_character.chill_evidence(weak) is None


def test_projected_sql_rows_and_hydrated_profiles_select_the_same_songs():
    items = [song('calm', energize=.25, release=.1, relax=.85),
             song('weak', energize=.1, release=.1, confidence=.1),
             song('relax-only', relax=.7)]
    rows = [dict(key=item['key'], intensity_evidence=radio_intensity.evidence(item),
                 chill_evidence=musical_character.chill_evidence(item)) for item in items]
    assert selections(rows) == selections(items)


def test_firestarter_new_artist_mean_excludes_it_from_ten_percent_chill():
    firestarter = song('Firestarter', energize=.6776971802661365, release=.47002897423989265,
                       confidence=.37556022945423667)
    assert not radio_intensity.allows(firestarter, .1)


def test_active_preview_keeps_relax_only_song_and_skips_unknown_or_strong_activation():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from yt_playlist.rec.radio_directions import RadioDirections
    from yt_playlist.rec.radio_policy import CandidateView, RadioPolicy

    seed = {**song('seed', energize=.2), 'video_id': 'seed-video'}
    unknown = song('unknown')
    full_on = song('full-on', relax=1., release=.9)
    relaxed = song('relaxed', relax=.8)
    later = song('later', energize=.05)
    candidates = SimpleNamespace(tuning={'theme': .5, 'energy': .1}, blocked=set(), muted=set(),
                                 refresh_exclusions=Mock(), next_track=Mock(return_value=None))
    directions = RadioDirections(candidates, seed)
    directions.slots[0] = {'tracks': [unknown, full_on, relaxed, later]}
    view = CandidateView(candidates, directions, (seed,), frozenset(), frozenset())

    assert not directions._allowed(unknown)
    assert not directions._allowed(full_on)
    assert directions._allowed(relaxed)
    assert RadioPolicy(SimpleNamespace(), lambda: 100).next_track(view) is relaxed
    candidates.next_track.assert_not_called()
    assert directions.slots[0]['tracks'] == [unknown, full_on, relaxed, later]
