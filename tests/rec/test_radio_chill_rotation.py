"""Chill must preserve listening rotation before narrowing published candidates."""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from random import Random

import pytest

from tests.radio_candidate_support import intensity_inputs
from yt_playlist.rec import radio_intensity, radio_rotation, radio_tuned
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.rec.radio_genres import GenrePolicy


def ranked_inputs(inputs, *, comfort=.5):
    rows = []
    for group, tracks in inputs.pools.items():
        for track in tracks:
            index = len(rows)
            kind = radio_rotation.KINDS[index % 3]
            value = {'familiar': .08, 'unplayed': .24, 'new': .38}[kind]
            inputs.profiles[track['key']]['vibes']['intensity_fits']['energize']['score'] = value
            track.update(plays=10 if kind == 'familiar' else 0, _radio_fresh=kind == 'new')
            rows.append({**track, 'purpose': 'membership', 'mode_key': group, 'pool_id': 1,
                         'rank': index, 'score': 1 - index / len(inputs.tracks),
                         'intensity_evidence': value, 'intensity_confidence': 1,
                         'chill_evidence': 1 - value,
                         'heard': kind == 'familiar', 'last_started': None, 'last_offered': None})
    candidates = RadioCandidates(inputs.store, 1_000_000, {'comfort': comfort, 'energy': .1, 'theme': .5})
    candidates.rng.seed(1944)
    candidates._tuning_read = True
    candidates.lazy_modes = set(candidates.pools)
    candidates.prepared.tuning_ranks = lambda *_, **__: deepcopy(rows)
    candidates.prepared.hydrate_tuning_ranks = lambda ranks: [deepcopy(inputs.tracks[row['key']]) for row in ranks]
    return candidates, rows


@pytest.mark.parametrize('wanted', radio_rotation.KINDS)
def test_due_category_survives_a_different_preferred_intensity_band(wanted):
    rows = [dict(key=kind, video_id=kind, purpose='membership', genre='Ambient',
                 intensity_evidence=value, chill_evidence=1 - value, _radio_rotation=kind)
            for kind, value in zip(radio_rotation.KINDS, (.08, .24, .38))]
    bands = {radio_intensity.band(row['intensity_evidence']): [row] for row in rows}
    preference = radio_intensity.preference(.1, 0, rng=Random(1944))
    history = [{'_radio_rotation_slot': kind} for kind in radio_rotation.KINDS if kind != wanted]
    selected = radio_tuned.fill_tier(bands, {}, preference, history, .5, set(), set(), GenrePolicy(.5, []), now=0)
    assert selected and {row['_radio_rotation'] for row in selected} == {wanted}


def test_missing_category_lends_its_share_before_drawing_intensity():
    history = [{'_radio_rotation_slot': 'familiar'}]
    rows = [dict(key=kind, purpose='membership', genre='Ambient', intensity_evidence=value,
                 chill_evidence=1 - value, _radio_rotation=kind) for kind, value in (('familiar', .08), ('unplayed', .24))]
    bands = {radio_intensity.band(row['intensity_evidence']): [row] for row in rows}
    preference = radio_intensity.preference(.1, 0, rng=Random(1944))
    selected = radio_tuned.fill_tier(bands, {}, preference, history, .5, set(), set(), GenrePolicy(.5, []), now=0)
    assert [row['key'] for row in selected] == ['unplayed']


def test_rotation_does_not_override_artist_spacing_or_chill_evidence():
    history = [dict(key='heard', artist='Recent artist', artist_ids=['artist:1'],
                    _radio_rotation_slot='familiar')]
    rows = [dict(key='recent-new', artist='Different displayed credit', artist_ids=['artist:1'],
                 purpose='fresh', genre='Ambient', intensity_evidence=.24, chill_evidence=.76, _radio_rotation='new'),
            dict(key='energetic-new', artist='Another artist', purpose='fresh', genre='Ambient',
                 intensity_evidence=.8, chill_evidence=.2, _radio_rotation='new'),
            dict(key='unknown-new', artist='Unknown intensity artist', purpose='fresh', genre='Ambient',
                 intensity_evidence=None, chill_evidence=None, _radio_rotation='new'),
            dict(key='unplayed', artist='Rested artist', purpose='membership', genre='Ambient',
                 intensity_evidence=.3, chill_evidence=.7, _radio_rotation='unplayed')]
    preference = radio_intensity.preference(.1, 0, rng=Random(1944))
    selected = radio_tuned.fill_tier({0: rows}, {}, preference, history, .5,
                                         set(), set(), GenrePolicy(.5, []), now=0)
    assert [row['key'] for row in selected] == ['unplayed']
    # With every other recording excluded, an artist can still fill the pool;
    # missing or out-of-range intensity cannot do so.
    selected = radio_tuned.fill_tier({0: rows}, {}, preference, history, .5,
                                         {'unplayed'}, set(), GenrePolicy(.5, []), now=0)
    assert [row['key'] for row in selected] == ['recent-new']


def test_recent_single_song_bands_get_soft_rest_before_the_draw():
    now = 40 * 86400
    rows = [dict(key='yesterday', purpose='membership', genre='Ambient', intensity_evidence=.21,
                 chill_evidence=.79, _radio_rotation='familiar', _radio_last_started=now-34*3600),
            dict(key='rested', purpose='membership', genre='Ambient', intensity_evidence=.29,
                 chill_evidence=.71, _radio_rotation='familiar', _radio_last_started=now-30*86400)]
    bands = {radio_intensity.band(row['intensity_evidence']): [row] for row in rows}
    before, after = Counter(), Counter()
    rng = Random(1944)
    for position in range(400):
        preference = radio_intensity.preference(.1, position, rng=rng)
        before[radio_intensity.narrow(rows, preference)[0]['key']] += 1
        chosen = radio_tuned.fill_tier(bands, {}, preference, [], .5, set(), set(), GenrePolicy(.5, []), now=now)
        after[chosen[0]['key']] += 1
    assert 0 < after['yesterday'] < before['yesterday']
    assert after['rested'] > before['rested']


def test_rest_uses_the_best_alternative_without_counting_band_population():
    now = 40 * 86400
    recent = dict(key='recent', intensity_evidence=.21, chill_evidence=.79, _radio_last_started=now-34*3600)
    older = dict(key='older', intensity_evidence=.29, chill_evidence=.71)
    rng = Random(1944)
    for position in range(100):
        preference = radio_intensity.preference(.1, position, rng=rng)
        sparse = [recent, older]
        rested = radio_intensity.rested(preference, sparse, now)
        chosen = radio_intensity.narrow(sparse, rested)
        assert radio_intensity.narrow(sparse, radio_intensity.rested(rested, sparse, now)) == chosen
        dense = [recent] * 1000 + [older]
        assert radio_intensity.narrow(sparse, radio_intensity.rested(preference, dense, now)) == chosen
        # A never-played alternative removes the band's recency disadvantage.
        available = [*sparse, dict(key='new-alternative', intensity_evidence=.21, chill_evidence=.79)]
        assert radio_intensity.narrow(sparse, radio_intensity.rested(preference, available, now)) == radio_intensity.narrow(sparse, preference)


@pytest.mark.parametrize('recent_field', ['_radio_last_started', '_radio_last_offered'])
def test_just_heard_or_shown_singleton_band_yields_to_a_rested_alternative(recent_field):
    now = 40 * 86400
    recent = dict(key='recent', purpose='membership', genre='Ambient', intensity_evidence=.21,
                  chill_evidence=.79, _radio_rotation='familiar', **{recent_field: now - 1})
    older = dict(key='older', purpose='membership', genre='Ambient', intensity_evidence=.29,
                 chill_evidence=.71, _radio_rotation='familiar', _radio_last_started=0)
    preference = radio_intensity.preference(.1, 0, rng=Random(1944))
    races = [1e9] * (radio_intensity.RESOLUTION + 1)
    races[radio_intensity.band(radio_intensity.selection_value(recent, preference))] = .1
    races[radio_intensity.band(radio_intensity.selection_value(older, preference))] = 1
    preference = replace(preference, band_races=tuple(races),
                         band_ranks=radio_intensity._band_ranks(races))
    bands = {0: [recent, older]}
    selected = radio_tuned.fill_tier(bands, {}, preference, [], .5, set(), set(),
                                         GenrePolicy(.5, []), now=now)
    assert [row['key'] for row in selected] == ['older']
    # Recency still cannot make a thin but playable library stop.
    selected = radio_tuned.fill_tier(bands, {}, preference, [], .5, {'older'}, set(),
                                         GenrePolicy(.5, []), now=now)
    assert [row['key'] for row in selected] == ['recent']


def test_all_four_chill_previews_and_continuations_keep_midpoint_rotation(intensity_inputs):
    candidates, _ = ranked_inputs(intensity_inputs)
    try:
        seed = candidates.pools['1'][0]
        history = [{**seed, '_radio_rotation_slot': 'familiar'}]
        directions = RadioDirections(candidates, seed)
        directions.energy_start = 1
        assert directions.update(history, [], 0, force=True, depth=1)
        heads = [branch['tracks'][0]['key'] for branch in directions.slots]
        directions.fill(history, selected=0)
        assert heads == [branch['tracks'][0]['key'] for branch in directions.slots]
        for branch in directions.slots:
            tracks = branch['tracks']
            assert len(tracks) == 6
            assert set(track['_radio_rotation_slot'] for track in tracks) == set(radio_rotation.KINDS)
            assert all(radio_intensity.permits(radio_intensity.evidence(track), .1) for track in tracks)
            continued = directions.continue_sequence(history, tracks, branch['anchor'], (), depth=24)
            assert len(continued) == 24
            counts = Counter(track['_radio_rotation_slot'] for track in continued)
            assert min(counts[kind] for kind in radio_rotation.KINDS) >= 7
            assert all(radio_intensity.permits(radio_intensity.evidence(track), .1) for track in continued)
    finally:
        candidates.close()


def test_ranked_bridge_follows_eligible_waypoints_before_widening(intensity_inputs):
    candidates, rows = ranked_inputs(intensity_inputs)
    try:
        seed = candidates.pools['1'][0]
        picker = radio_tuned.tuned_fill_picker(candidates, [seed], energy=True)
        excluded = set()
        for group in ('5', '4'):
            chosen = picker([seed], None, {}, excluded, seed, 0, (),
                            preferred_group='5', waypoints=('5', '4'))
            assert candidates.cluster_for(chosen) == group
            excluded.update(row['key'] for row in rows if row['mode_key'] == group)
        assert picker([seed], None, {}, excluded, seed, 0, (),
                      preferred_group='5', waypoints=('5', '4'))
    finally:
        candidates.close()


@pytest.mark.parametrize('different_group', [False, True])
def test_recent_favorites_do_not_hide_an_older_fitting_alternative(
        intensity_inputs, different_group):
    candidates, rows = ranked_inputs(intensity_inputs, comfort=1)
    try:
        recent = [row for row in rows if row['mode_key'] == '1']
        older = next(row for row in rows if row['mode_key'] == ('2' if different_group else '1')
                     and row['key'] != recent[0]['key'])
        selected = [row for row in recent if row is not older]
        # Put more high-ranked recently played songs before the older choice
        # than the bounded shortlist can retain.
        selected += [row for row in rows if row['mode_key'] == '9'][:20]
        for row in selected:
            row.update(mode_key='1', heard=True, _radio_fresh=False, intensity_evidence=.24, chill_evidence=.76,
                       last_started=candidates.prepared_at - 34 * 3600, score=1)
        older.update(heard=True, _radio_fresh=False, intensity_evidence=.24, chill_evidence=.76,
                     last_started=candidates.prepared_at - 30 * 86400, score=.8, rank=1000)
        selected.append(older)
        for row in selected:
            intensity_inputs.tracks[row['key']].update(plays=10, _radio_fresh=False)
            intensity_inputs.profiles[row['key']]['vibes']['intensity_fits']['energize']['score'] = .24
        rows[:] = selected
        seed = candidates.pools['3'][0]
        picker = radio_tuned.tuned_fill_picker(candidates, [seed], energy=True)
        chosen = picker([seed], None, {}, set(), seed, 0, (), preferred_group='1')
        assert chosen and chosen['key'] == older['key']
        # Rest remains a preference: favorites can still fill an exhausted pool.
        chosen = picker([seed], None, {}, {older['key']}, seed, 1, (), preferred_group='1')
        assert chosen and chosen['key'] in {row['key'] for row in selected if row is not older}
    finally:
        candidates.close()
