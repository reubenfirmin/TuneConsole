"""Session character bounds and broad mix choices, independent of taste ranking."""
import pytest
from random import Random
from unittest.mock import Mock

from tests.radio_candidate_support import intensity_inputs
from yt_playlist.rec import musical_character, radio_intensity, radio_ranking
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.rec.radio_policy import CandidateView, RadioPolicy


def track(score):
    if score is None:
        return {'key': 'unknown'}
    return {'key': str(score), 'musical': {'vibes': {'intensity_fits': {
        'energize': {'score': score, 'source': 'audio_measurement', 'support': 1}}}}}


def scores(items):
    return [radio_intensity.evidence(item) for item in items]


@pytest.mark.parametrize('share,low,high', [
    (0, 0, .35), (.12, 0, .506), (.25, 0, .675), (.5, 0, 1),
    (.75, .325, 1), (.88, .494, 1), (1, .65, 1),
])
def test_energy_window_keeps_both_boundaries_in_live_and_prepared_choices(share, low, high):
    assert radio_intensity.energy_window(share) == (low, high)
    pref = radio_intensity.preference(share, 0, rng=Random(2830))
    for score in (low, high):
        assert radio_intensity.narrow([track(score)], pref) == [track(score)]
        assert radio_intensity.band_priority(radio_intensity.band(score), pref) < float('inf')
    for score in (low - .0001, high + .0001):
        if 0 <= score <= 1:
            assert not radio_intensity.narrow([track(score)], pref)


def test_chill_session_rejects_full_on_even_at_a_scheduled_lift():
    # Retained specialist intensities from the reported session (#1933).
    calm = [track(value) for value in (.25636, .26636, .25267, .25872, .27060)]
    candidates = [*calm, track(.41), track(.541406), track(.8047414629754197), track(None)]
    chosen = []
    rng = Random(1933)
    for position in range(400):
        eligible = radio_intensity.narrow(candidates, radio_intensity.preference(.08, position, rng=rng))
        chosen.extend(scores(eligible))
        assert eligible
        assert all(value is not None and value <= .454 for value in scores(eligible))
    assert .41 in chosen  # Modest lifts remain possible.
    assert .541406 not in chosen
    assert .8047414629754197 not in chosen
    assert sum(value < .3 for value in chosen) > len(chosen) / 2


def test_both_alternates_broad_calm_and_full_on_ranges():
    candidates = [track(value) for value in (.1, .25, .45, .6, .72, .96)]
    rng = Random(1933)
    choices = [scores(radio_intensity.narrow(candidates, radio_intensity.preference(.5, position, rng=rng)))[0]
               for position in range(400)]
    assert set(choices) == {.1, .25, .45, .6, .72, .96}
    assert sum(choices[::2]) > sum(choices[1::2])


@pytest.mark.parametrize('share', [.79, .85, 1.])
def test_full_on_admits_a_broad_range_including_below_slider_scores(share):
    candidates = [track(value) for value in (.52, .62, .72, .85, .96)]
    rng = Random(1933)
    choices = [scores(radio_intensity.narrow(candidates, radio_intensity.preference(share, position, rng=rng)))[0]
               for position in range(400)]
    assert {.72, .85, .96}.issubset(choices)
    # Eligibility is distinct from the outcome of a finite weighted sample.
    # Even a rare low band remains usable if it is the available continuation.
    preference = radio_intensity.preference(share, 0, rng=rng)
    for candidate in candidates:
        allowed = share < 1 or radio_intensity.evidence(candidate) >= .65
        assert radio_intensity.narrow([candidate], preference) == ([candidate] if allowed else [])
    assert sum(value >= .72 for value in choices) > len(choices) / 2


def test_many_moderate_songs_cannot_swamp_a_smaller_energetic_band():
    sparse = [track(.52), track(.8)]
    dense = [{**track(.52), 'key': f'moderate-{index}'} for index in range(1000)] + [track(.8)]

    def selections(items):
        rng = Random(1933)
        return [scores(radio_intensity.narrow(items, radio_intensity.preference(.85, position, rng=rng)))[0]
                for position in range(200)]

    choices = selections(sparse)
    assert selections(dense) == choices
    assert choices.count(.8) > choices.count(.52)


def test_band_draw_stays_fixed_through_probes_and_final_choice():
    preference = radio_intensity.preference(.85, 0, rng=Random(1933))
    candidates = [track(value) for value in (.52, .62, .72, .85, .96)]
    chosen = radio_intensity.narrow(candidates, preference)
    assert radio_intensity.narrow(candidates, preference) == chosen
    assert radio_intensity.narrow(chosen, preference) == chosen


def test_boundary_bands_keep_permitted_scores_and_filter_exact_values():
    preference = radio_intensity.preference(.071, 0, rng=Random(1933))
    assert radio_intensity.band_priority(radio_intensity.band(.442), preference) < float('inf')
    assert radio_intensity.narrow([track(.442)], preference) == [track(.442)]
    assert radio_intensity.narrow([track(.443)], preference) == []


def test_high_mix_keeps_softer_variety_without_extreme_calm():
    candidates = [track(value) for value in (.04, .4, .5, .62, .72, .96)]
    previous = track(.96)
    rng = Random(1933)
    choices = [scores(radio_intensity.narrow(candidates, radio_intensity.preference(.85, 3, previous, rng=rng)))[0]
               for _ in range(200)]
    assert set(choices) == {.5, .62, .72}


def test_no_fallback_outside_the_chill_session_range():
    candidates = [track(.804741), track(.96), track(None)]
    for position in range(25):
        assert radio_intensity.narrow(candidates, radio_intensity.preference(.08, position)) == []


def test_an_intense_only_catalog_does_not_redefine_chill_as_its_quietest_song():
    assert not radio_intensity.permits(.8, .08)
    assert not radio_intensity.permits(.9, .08)


def test_unknown_evidence_is_not_calm_and_does_not_displace_supported_choices():
    unknown = track(None)
    assert radio_intensity.narrow([unknown], radio_intensity.preference(.08, 0)) == []
    assert radio_intensity.narrow([unknown, track(.72)], radio_intensity.preference(.85, 0)) == [track(.72)]
    assert radio_intensity.narrow([unknown], radio_intensity.preference(.5, 0)) == [unknown]


@pytest.mark.parametrize('captured', [False, True])
def test_confidence_softly_favors_reliable_intensity_without_excluding_estimates(captured):
    reliable = {**track(.72), 'key': 'measured', '_radio_rotation': 'familiar'}
    uncertain = {**track(.72), 'key': 'estimated', '_radio_rotation': 'familiar'}
    uncertain['musical']['vibes']['intensity_fits']['energize'].update(
        source='artist_genre', support=.2, variance=.1)
    assert musical_character.intensity_confidence(reliable) == 1
    assert musical_character.intensity_confidence(uncertain) == pytest.approx(.12)
    if captured:
        for item in (reliable, uncertain):
            item['_radio_intensity_confidence'] = musical_character.intensity_confidence(item)
            item['_radio_intensity'] = .72
            del item['musical']
    choose = lambda items, taste: radio_ranking.select_next(items, [], comfort=1, now=0,
        score=lambda item: taste[item['key']], similarity=lambda *args: 0, other_anchors=[],
        rng=Mock(random=lambda: 0), intensity=True)
    assert choose([uncertain, reliable], {'measured': .8, 'estimated': .8})['key'] == 'measured'
    assert choose([uncertain], {'estimated': .8})['key'] == 'estimated'
    # Better taste fit still wins; confidence is not a mandatory tier.
    assert choose([uncertain, reliable], {'measured': .6, 'estimated': .8})['key'] == 'estimated'


@pytest.mark.parametrize('path', ['next', 'alternative', 'continuation'])
def test_chill_keeps_its_range_across_candidate_paths(intensity_inputs, request, path):
    candidates = RadioCandidates(intensity_inputs.store, 1000, {'energy': .08, 'theme': .5, 'comfort': .5})
    request.addfinalizer(candidates.close)
    seed = intensity_inputs.pools['1'][0]
    if path == 'next':
        selected = [candidates.next_track([seed], mix_position=6)]  # A scheduled lift.
    elif path == 'alternative':
        selected = [candidates.direction_anchor([seed], [], mix_position=6)]
    else:
        directions = RadioDirections(candidates, seed)
        directions.energy_start = 1
        selected = directions.continue_sequence([seed], [], seed, (), depth=20)
        assert len(selected) == 20
    assert selected and all(item and radio_intensity.evidence(item) == .04 for item in selected)


def test_chill_exploration_skips_intense_and_unknown_before_a_supported_gap(intensity_inputs, request):
    pools = intensity_inputs.pools
    unknown, calm = pools['1'][7], intensity_inputs.quiet[0]
    intensity_inputs.profiles[unknown['key']]['vibes']['intensity_fits'] = {}
    store = intensity_inputs.store
    store.radio_catalog.gap_library_tracks = lambda **kwargs: [pools['1'][6], unknown, calm]
    store.radio_catalog.gap_discovery_tracks = lambda **kwargs: []
    candidates = RadioCandidates(store, 1000, {'energy': .08, 'theme': .5, 'comfort': .5})
    request.addfinalizer(candidates.close)
    selected = candidates.gap_pick(pools['1'][:6], mix_position=6)
    assert selected and selected['key'] == calm['key']


def test_chill_relaxes_genre_pin_to_keep_chill_intensity_when_no_chill_tracks_match_genre(intensity_inputs, request):
    candidates = RadioCandidates(intensity_inputs.store, 1000, {'energy': .08, 'theme': 1., 'comfort': .5})
    request.addfinalizer(candidates.close)
    seed = intensity_inputs.pools['1'][0]
    pick = candidates.next_track([seed], mix_position=6)
    assert pick is not None
    assert pick.get('_radio_relaxed_genre') == 'electronic'
    assert radio_intensity.evidence(pick) <= .454


def test_chill_startup_uses_the_range_aware_picker(intensity_inputs, request, monkeypatch):
    candidates = RadioCandidates(intensity_inputs.store, 1000, {'energy': .08, 'theme': .5, 'comfort': .5})
    request.addfinalizer(candidates.close)
    monkeypatch.setattr(candidates, 'lazy_modes', {'1'})
    monkeypatch.setattr(candidates, 'cluster_members', {'1': len(intensity_inputs.pools['1'])})
    seed = intensity_inputs.pools['1'][0]
    view = CandidateView(candidates, None, (seed,), frozenset(), frozenset())
    policy = RadioPolicy(intensity_inputs.store, lambda: 1000)
    assert policy.startup_tracks(view, 2) == []
    assert radio_intensity.evidence(policy.next_track(view)) == .04


def test_automatic_append_preserves_eligible_preview_and_passes_mix_position(intensity_inputs, request, monkeypatch):
    candidates = RadioCandidates(intensity_inputs.store, 1000, {'energy': .08, 'theme': .5, 'comfort': .5})
    request.addfinalizer(candidates.close)
    monkeypatch.setattr(candidates, 'gap_pick', lambda *args, **kwargs: None)
    history = intensity_inputs.pools['1'][:4]
    calm = intensity_inputs.quiet[0]
    directions = RadioDirections(candidates, history[-1])
    directions.energy_start = 2
    # A retained preview from the old policy may contain an out-of-range song.
    directions.slots[0] = {'tracks': [intensity_inputs.pools['1'][6], calm]}
    view = CandidateView(candidates, directions, tuple(history), frozenset(), frozenset())
    policy = RadioPolicy(intensity_inputs.store, lambda: 1000)
    assert policy.next_track(view)['key'] == calm['key']
    directions.slots[0] = None
    fallback = Mock(spec=candidates.next_track, return_value=calm)
    monkeypatch.setattr(candidates, 'next_track', fallback)
    assert policy.next_track(view)['key'] == calm['key']
    assert fallback.call_args.kwargs['mix_position'] == 2
