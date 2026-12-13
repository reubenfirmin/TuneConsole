"""Contrast musical range, concentration, missing details and continued listening."""
from datetime import datetime, UTC

import pytest

from yt_playlist.rec import eclecticism as E, musical_profiles
from yt_playlist.util import genre_map

NOW = datetime(2026, 12, 3, 18, tzinfo=UTC).timestamp()


def profile(**values):
    return musical_profiles.resolve([], overrides=values)


def axis(result, name, layer='combined'):
    return next(axis for axis in result['layers'][layer]['axes'] if axis['key'] == name)


def play(index=1, *, key='song', at=NOW-1000, audible=None, generated=False, **extra):
    return {'id': index, 'account_id': 1, 'video_id': 'video', 'identity_key': key,
            'playlist_ytm_id': 'queue', 'played_at': at, 'audible_s': audible,
            'track_duration': 120., 'live': True, 'generated': generated, **extra}


def event(kind, at, position=None, *, state=None, volume=None, paused=None):
    return {'account_id': 1, 'video_id': 'video', 'playlist_ytm_id': 'queue',
            'kind': kind, 'at': at, 'position': position,
            'playback_state': state, 'volume': volume, 'paused': paused}


def test_normalized_spread_responds_to_balance_and_same_genre_sound():
    profiles = {'a': profile(intensity=0), 'b': profile(intensity=1)}
    balanced = E.calculate([], {'a': 1., 'b': 1.}, {}, profiles)
    concentrated = E.calculate([], {'a': 9., 'b': 1.}, {}, profiles)
    assert balanced['score'] == pytest.approx(100)
    assert concentrated['score'] == pytest.approx(36)
    assert E.calculate(['a'], {}, {}, profiles)['score'] == 0
    assert E.calculate(['a', 'b'], {}, {}, {'a': profile(intensity=.5), 'b': profile(intensity=.5)})['score'] == 0
    genres = dict.fromkeys(profiles, 'Techno')
    contrasting = E.calculate(['a', 'b'], {}, genres, profiles)
    similar = E.calculate(['a', 'b'], {}, genres, {'a': profile(intensity=.4), 'b': profile(intensity=.5),
                                                'reference-low': profile(intensity=0),
                                                'reference-high': profile(intensity=1)})
    assert axis(contrasting, 'style')['value'] == 0
    assert contrasting['score'] > similar['score'] > 0


def test_twenty_unrelated_balanced_styles_cover_more_range_than_two(monkeypatch):
    # Idealized independent styles check the scale without claiming that the
    # real taxonomy contains twenty mutually unrelated families.
    monkeypatch.setattr(genre_map, 'subgenre', lambda value: value)
    monkeypatch.setattr(genre_map, 'family', lambda value: value or '')
    monkeypatch.setattr(genre_map, 'family_distance', lambda a, b: float(a != b))
    genres = {str(index): str(index) for index in range(20)}
    for count, expected in ((1, 0), (2, 100*.5/.95), (20, 100)):
        weights = dict.fromkeys((str(index) for index in range(count)), 1)
        fingerprint = E.fingerprint(weights, genres, {})
        assert fingerprint['axes'][0]['value'] == pytest.approx(expected)
        assert fingerprint['score'] is None


def test_related_family_distances_set_the_attainable_style_maximum(monkeypatch):
    monkeypatch.setattr(genre_map, 'subgenre', lambda value: value)
    monkeypatch.setattr(genre_map, 'family', lambda value: value or '')
    monkeypatch.setattr(genre_map, 'family_distance', lambda a, b:
                        0. if a == b else .2 if {a, b} == {'a', 'b'} else 1.)
    genres = {key: key for key in 'abc'}
    # For p(a)=p(b)=x and p(c)=1-2x, expected distance is
    # 4x - 7.6x². Its maximum is 10/19 at (5/19, 5/19, 9/19).
    balanced = E.fingerprint(dict.fromkeys('abc', 1), genres, {})['axes'][0]['value']
    assert balanced == pytest.approx(100*(4.4/9)/(10/19))
    optimal = E.fingerprint({'a': 5, 'b': 5, 'c': 9}, genres, {})['axes'][0]['value']
    assert optimal == pytest.approx(100)
    assert E.fingerprint({'a': 1, 'b': 1}, genres, {})['axes'][0]['value'] == pytest.approx(19)


def test_style_does_not_mistake_uniform_stationary_weights_for_the_maximum(monkeypatch):
    monkeypatch.setattr(genre_map, 'subgenre', lambda value: value)
    monkeypatch.setattr(genre_map, 'family', lambda value: value or '')
    monkeypatch.setattr(genre_map, 'family_distance', lambda a, b:
                        0. if a == b else 1. if {a, b} in ({'a', 'b'}, {'c', 'd'}) else .1)
    genres = {key: key for key in 'abcd'}
    # Equal shares give .3, but either unrelated pair can reach .5.
    assert E.fingerprint(dict.fromkeys('abcd', 1), genres, {})['axes'][0]['value'] == pytest.approx(60)
    assert E.fingerprint(dict.fromkeys('ab', 1), genres, {})['axes'][0]['value'] == pytest.approx(100)


def test_each_axis_has_the_same_zero_and_hundred_meaning():
    names = {name for _key, _label, names in E.AXES for name in names}
    features = {key: {name: (value, 1.) for name in names} for key, value in (('a', 0.), ('b', 1.))}
    genres = {'a': 'Techno', 'b': 'Jazz'}
    for weights, expected in (({'a': 1, 'b': 1}, 100), ({'a': 9, 'b': 1}, 36), ({'a': 1}, 0)):
        result = E.fingerprint(weights, genres, features)
        assert all(row['value'] == pytest.approx(expected) for row in result['axes'])
        assert result['score'] == pytest.approx(expected)


def test_tempo_normalizes_to_the_supported_circle_instead_of_an_unreachable_endpoint():
    profiles = {key: profile(bpm=bpm) for key, bpm in zip('abc', (60, 75, 90))}
    # Three equally supported positions have circular ranks 1/6, 1/2, 5/6.
    # Their maximum expected distance is 4/9, attained by equal shares.
    broad = E.calculate(['a', 'b', 'c'], {}, {}, profiles)
    assert axis(broad, 'rhythm')['value'] == pytest.approx(100)
    # A balanced pair covers only 3/4 of that attainable spread.
    pair = E.calculate(['a', 'b'], {}, {}, profiles)
    assert axis(pair, 'rhythm')['value'] == pytest.approx(75)
    assert axis(E.calculate([], {'a': 9, 'b': 1}, {}, profiles), 'rhythm')['value'] == pytest.approx(27)


def test_likes_and_listening_share_one_number_without_replay_or_source_bias():
    assert E.interests(['a', 'b'], {'b': 10, 'c': 10}) == {'a': .25, 'b': .5, 'c': .25}
    assert E.interests(['a', 'a'], {}) == {'a': 1.}
    assert E.interests([], {'b': 9, 'c': 1}) == {'b': .9, 'c': .1}
    profiles = {'a': profile(intensity=0), 'b': profile(intensity=1)}
    result = E.calculate(['a'], {'b': 8}, {}, profiles)
    assert result['score'] == 100
    assert result['layers']['likes']['score'] == result['layers']['listening']['score'] == 0


def test_missing_details_remain_unknown_instead_of_zero_or_maximum_distance():
    assert E.calculate(['a', 'b'], {}, {}, {})['score'] is None
    result = E.calculate(['a', 'b'], {}, {}, {'a': profile(intensity=.5)})
    assert result['score'] is None
    assert axis(result, 'energy')['value'] is None
    complete = E.calculate(['a', 'b'], {}, {}, {'a': profile(intensity=0), 'b': profile(intensity=1)})
    partial = E.calculate(['a', 'b', 'unknown'], {}, {}, {'a': profile(intensity=0), 'b': profile(intensity=1)})
    assert partial['score'] == pytest.approx(complete['score']) == pytest.approx(100)
    assert axis(partial, 'energy')['coverage'] == pytest.approx(1/3)
    assert partial['estimated']
    assert all(axis['value'] is None for axis in partial['layers']['combined']['axes'] if axis['key'] != 'energy')


def test_genre_priors_and_artist_estimates_do_not_invent_sound_evidence():
    inherited = profile()
    inherited['dimensions'] = {'intensity': {'value': 1., 'support': .8, 'kind': 'inherited'}}
    inherited['vibes'] = {'fits': {'energize': {'score': 1, 'support': 1, 'source': 'artist'}}}
    assert E.sound(inherited) == {}
    assert E.calculate(['a', 'b'], {}, {'a': 'Techno', 'b': 'Jazz'},
                       {'a': inherited, 'b': musical_profiles.resolve([], genre='Jazz')})['score'] is None
    measured = {'vibes': {'fits': {'energize': {'score': .8, 'support': .7, 'source': 'audio_measurement'},
                                 'release': {'score': .2, 'support': 1., 'source': 'artist'}}}}
    assert E.sound(measured) == {'audio_intensity': (.8, .7)}


def test_correlated_energy_has_one_vote_and_tempo_allows_half_time():
    weights = {'a': 1, 'b': 1}
    features = {'a': {'intensity': (0., 1.), 'acoustic': (0., 1.)},
                'b': {'intensity': (1., 1.), 'acoustic': (.2, 1.)}}
    original = E.fingerprint(weights, {}, features)
    for name in ('aggression', 'relaxed', 'density'):
        features['a'][name], features['b'][name] = (0., 1.), (1., 1.)
    assert E.fingerprint(weights, {}, features)['score'] == original['score'] == pytest.approx(100)
    same = E.calculate(['a', 'b'], {}, {}, {'a': profile(bpm=60), 'b': profile(bpm=120)})
    different = E.calculate(['a', 'b'], {}, {}, {'a': profile(bpm=60), 'b': profile(bpm=90)})
    assert same['score'] == pytest.approx(0)
    assert different['score'] > 0


def test_audible_fractions_count_generated_manual_and_local_equally():
    plays = [play(1, key='generated', audible=60, generated=True), play(2, key='manual', audible=60),
             play(3, key='local', audible=60, video_id=None, local_entry_id=7),
             play(4, key='quick_skip', audible=5), play(5, key='start'),
             play(6, key='history_only', live=False)]
    weights, evidence = E.listening_weights(plays, [], NOW)
    assert weights == {'generated': .5, 'manual': .5, 'local': .5}
    assert evidence['qualified_plays'] == 3
    weights, _ = E.listening_weights([play(1, audible=120), play(2, audible=120),
                                    play(3, at=NOW-86400, audible=120)], [], NOW)
    assert weights == {'song': 2}
    assert E.listening_weights([play(audible=120, at=NOW-E.YEAR_S-1)], [], NOW)[0] == {}


def test_native_progress_excludes_pause_mute_seek_rewind_and_missing_heartbeats():
    start = NOW-1000
    samples = [('tick', 0, 0, {}), ('tick', 30, 30, {}),
               ('state', 40, 40, {'state': 'paused'}), ('state', 60, 40, {'state': 'playing'}),
               ('tick', 90, 70, {}), ('volume', 100, 80, {'volume': 0}),
               ('tick', 130, 110, {}), ('volume', 140, 120, {'volume': 1}),
               ('tick', 170, 150, {}), ('tick', 180, 500, {}),
               ('tick', 300, 620, {}), ('track_exit', 310, 630, {}), ('bye', 310, 630, {})]
    events = [event(kind, start+at, position, **payload) for kind, at, position, payload in samples]
    weights, evidence = E.listening_weights([play(at=start, track_duration=1000)], events, NOW)
    assert weights == {'song': pytest.approx(.12)}
    assert evidence['qualified_plays'] == 1
    rewind = [event('tick', start, 0), event('tick', start+30, 30),
              event('tick', start+31, 0), event('tick', start+61, 30), event('ended', start+61, 30)]
    assert E.listening_weights([play(at=start)], rewind, NOW)[0] == {'song': .25}
    assert E.listening_weights([play(at=start, audible=30)], events, NOW)[0] == {'song': .25}


@pytest.mark.parametrize('audible', [None, 40])
def test_native_intervals_split_local_midnight_and_match_accounts_queues_and_plays(audible):
    boundary = datetime(2026, 12, 3, 6, tzinfo=UTC).timestamp()
    events = [event('tick', boundary-20, 0), event('tick', boundary+20, 40)]
    first = play(at=boundary-20, track_duration=40, audible=audible)
    weights, _ = E.listening_weights([first, play(2, at=boundary+30, audible=120)], events, NOW,
                                     zone='America/Costa_Rica')
    assert weights == {'song': 1.5}
    for difference in ({'account_id': 2}, {'playlist_ytm_id': 'other'}, {'video_id': 'other'}):
        expected = {} if audible is None else {'song': 1.}
        assert E.listening_weights([first], [{**event, **difference} for event in events], NOW)[0] == expected
    stopped = [events[0], event('listen_start', boundary-10), events[1]]
    assert E.listening_weights([first], stopped, NOW)[0] == ({} if audible is None else {'song': 1.})


@pytest.mark.parametrize('audible, expected', [(0, 1), (10, 1), (20, 1.125), (40, 1.25), (80, 1.25)])
def test_audible_total_preserves_timed_days_without_counting_pauses_or_duplicate_evidence(audible, expected):
    boundary = datetime(2026, 12, 3, 6, tzinfo=UTC).timestamp()
    first = play(at=boundary-20, track_duration=40, audible=audible)
    # Ten audible seconds precede midnight; after a pause, thirty follow it.
    events = [event('tick', boundary-20, 0),
              event('state', boundary-10, 10, state='paused'),
              event('state', boundary+20, 10, state='playing'),
              event('ended', boundary+50, 40)]
    weights, evidence = E.listening_weights([first, play(2, at=boundary+60, audible=120)], events, NOW,
                                            zone='America/Costa_Rica')
    assert weights == {'song': pytest.approx(expected)}
    assert evidence['qualified_plays'] == (1 if audible < 20 else 2)


def test_pair_blocks_keep_diagonal_zero():
    weights = dict.fromkeys((str(index) for index in range(300)), 1)
    features = {key: {'acoustic': (float(int(key) >= 150), 1)} for key in weights}
    result = E.fingerprint(weights, {}, features)
    assert result['score'] == pytest.approx(100)
    assert result['axes'][4]['coverage'] == pytest.approx(1)


def test_common_reference_distinguishes_broad_taste_from_narrow_taste():
    features = {str(index): {'acoustic': (index/100, 1.)} for index in range(101)}
    broad = E.fingerprint(dict.fromkeys(features, 1), {}, features)
    narrow = E.fingerprint(dict.fromkeys((str(index) for index in range(45, 56)), 1), {}, features)
    assert broad['score'] == pytest.approx(200*102/(3*101))
    assert 0 < narrow['score'] < 10 < broad['score'] < 70
    # A change of measurement units/compression does not alter empirical spread.
    compressed = {key: {'acoustic': (.45+.1*value['acoustic'][0], 1.)} for key, value in features.items()}
    assert E.fingerprint(dict.fromkeys(features, 1), {}, compressed)['score'] == pytest.approx(broad['score'])
    # One rare extreme must not define the scale for the entire main population.
    compressed['outlier'] = {'acoustic': (1., 1.)}
    assert E.fingerprint(dict.fromkeys(features, 1), {}, compressed)['score'] > 65


def test_sparse_dimensions_do_not_outvote_the_main_evidence_pool():
    profiles = {str(index): profile(intensity=index/99) for index in range(100)}
    weights = dict.fromkeys(profiles, 1)
    before = E.calculate([], weights, {}, profiles)
    profiles['0'] = profile(intensity=0, mood_acoustic=.5)
    profiles['1'] = profile(intensity=1/99, mood_acoustic=.5)
    after = E.calculate([], weights, {}, profiles)
    assert axis(after, 'acoustic')['value'] == 0
    assert 0 < before['score']-after['score'] < .1
    assert after['score'] == pytest.approx(sum(a['value']*a['coverage'] for a in after['layers']['combined']['axes']
        if a['value'] is not None)/sum(a['coverage'] for a in after['layers']['combined']['axes'] if a['value'] is not None))


def test_unlike_intensity_measurements_never_create_cross_source_contrast():
    profiles = {'a': profile(intensity=.1), 'b': profile(intensity=.2),
                'c': {'vibes': {'fits': {'energize': {'score': .8, 'support': 1, 'source': 'audio_measurement'}}}},
                'd': {'vibes': {'fits': {'energize': {'score': .9, 'support': 1, 'source': 'audio_measurement'}}}}}
    assert E.calculate(['a', 'c'], {}, {}, profiles)['score'] is None
    mixed = E.calculate(['a', 'b', 'c', 'd'], {}, {}, profiles)
    assert axis(mixed, 'energy')['known'] == 4
    assert axis(mixed, 'energy')['coverage'] == pytest.approx(1/6)
    assert mixed['estimated']


def test_layers_use_the_same_reference_even_when_one_layer_is_narrow():
    profiles = {str(index): profile(intensity=index/100) for index in range(101)}
    result = E.calculate(['49', '50', '51'], dict.fromkeys(profiles, 1), {}, profiles)
    assert result['layers']['likes']['score'] < 2
    assert result['layers']['listening']['score'] > 65
    assert result['layers']['likes']['score'] < result['score'] < result['layers']['listening']['score']


def test_circular_tempo_scale_and_dispersion_match_dense_reference_and_scale_to_large_libraries():
    import numpy as np
    rng = np.random.default_rng(7)
    for values in (
        np.array([1/6, 1/2, 5/6]),
        np.array([0.0, 0.5]),
        np.array([0.1, 0.2, 0.25]),
        np.sort(rng.uniform(0, 1, 17)),
        np.sort(rng.uniform(0, 0.4, 25)),
    ):
        gap = np.abs(values[:, None] - values)
        dense = 2 * np.minimum(gap, 1 - gap)
        assert E._maximum_circular_distance(values) == pytest.approx(E._maximum_distance(dense), abs=1e-11)
        weights = rng.uniform(0.1, 2.0, len(values))
        weights /= weights.sum()
        assert E._circular_dispersion(values, weights) == pytest.approx(
            float((dense * weights[:, None] * weights).sum()), abs=1e-12)
    large = np.sort(rng.uniform(0, 1, 2500))
    scale = E._maximum_circular_distance(large)
    assert 0.499 < scale <= 0.5
    uniform = np.full(len(large), 1.0 / len(large))
    assert 0.49 < E._circular_dispersion(large, uniform) <= scale
