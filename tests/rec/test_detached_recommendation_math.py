"""Recommendation rules over detached facts, without schema or model preparation."""
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock
import json

import numpy as np
import pytest

from tests.repository_mock_support import no_database
from yt_playlist.rec import (candidate_policy, content_model, eval_recs,
    graduation, layers, model_calculations, musical_preparation, ppr,
    score_weights, scoring, taste_context, taste_analysis, transient)

pytestmark = pytest.mark.usefixtures('no_database')


def test_centroids_skip_empty_and_opposing_members_and_default_to_uniform_weights():
    matrix = np.array([[2., 0.], [-2., 0.], [0., 4.]])
    assert taste_context._centroid_from_rows(matrix, []) is None
    assert taste_context._centroid_from_rows(matrix, [0, 1]) is None
    taste = taste_context._centroids_from_playlist_rows(matrix,
        [('cancelled', 1, [0, 1]), ('east', 2, [0]), ('north', 3, [2])], {})
    assert taste.titles == ['east', 'north'] and taste.pids == [2, 3]
    np.testing.assert_allclose(taste.centroids, np.eye(2))
    np.testing.assert_allclose(taste.weights, [.5, .5])


def test_axis_weights_preserve_mutes_and_unknown_metadata_neutrality():
    inputs = dict(keys=['jazz', 'rock', 'unknown'], gw={'jazz': 2., 'rock': 0.}, ew={}, aw={}, pw={},
        leans={}, standing={}, bfac={}, genres={'jazz': 'Jazz', 'rock': 'Rock'}, decades={},
        artists={}, pops={}, pop_min=70, fparams=(1., .5, 2.),
        genre_axes={'Jazz': ('jazz', None), 'Rock': ('rock', None)})
    weights, details = score_weights._compute_axis_weights(inputs, with_details=True)
    assert weights == {'jazz': 1., 'rock': 0., 'unknown': 1.}
    assert details['unknown']['metadata_present']['genre'] is False
    assert details['rock']['raw_product'] == 0


def test_axis_weight_modes_and_subset_details_agree_across_axes():
    inputs = dict(
        keys=['full', 'muted', 'sparse'],
        gw={'jazz': 2., 'bebop': 1.5, 'rock': 0.},
        ew={'1960': 1.4},
        aw={'Miles': 1.6, 'MutedArtist': 0.},
        pw={'mainstream': .8},
        leans={'genre:jazz': .3, 'era:1960': -.2},
        standing={'artist:Miles': 1.1},
        bfac={'jazz': 1.25},
        genres={'full': 'Bebop', 'muted': 'Rock'},
        decades={'full': '1960'},
        artists={'full': 'Miles', 'muted': 'MutedArtist'},
        pops={'full': 85, 'sparse': 40},
        pop_min=70,
        fparams=(1., .5, 2.),
        genre_axes={'Bebop': ('jazz', 'bebop'), 'Rock': ('rock', None)},
    )
    fast_mult, centers = score_weights._compute_axis_weights(inputs, with_details=False, with_centers=True)
    detail_mult, details = score_weights._compute_axis_weights(inputs, with_details=True)
    assert detail_mult == pytest.approx(fast_mult)

    fake_store = Mock()
    fake_store.rec_query.track_genres.return_value = inputs['genres']
    fake_store.rec_query.track_decades.return_value = inputs['decades']
    fake_store.rec_query.track_artists.return_value = inputs['artists']
    fake_store.rec_query.track_popularity.return_value = inputs['pops']
    fake_store.genres.feature_axes.return_value = inputs['genre_axes']

    subset_details = score_weights.axis_details_for_subset(
        fake_store, ['muted', 'sparse', 'full'], score_weights._axis_state(inputs), centers)
    assert set(subset_details) == {'full', 'muted', 'sparse'}
    for key in inputs['keys']:
        assert subset_details[key]['metadata_present'] == details[key]['metadata_present']
        assert subset_details[key]['axes'] == pytest.approx(details[key]['axes'])
        assert subset_details[key]['raw_product'] == pytest.approx(fast_mult[key])
    assert fast_mult['muted'] == 0.0


def test_fingerprint_hides_facets_and_promotes_pinned_subgenres_without_duplicates():
    inputs = dict(bd={'families': {'jazz': .7, 'rock': .3}, 'breadth': .6},
        w={'genre:jazz': 1.5}, leans={'genre:bebop': 1.2}, hidden={'genre:rock'},
        tleans={'genre:jazz': .2}, fgain=1., fmin=.5, fmax=2.,
        family_members={'jazz': ['jazz', 'bebop', 'swing']}, era_shares=[('1960', 1.)],
        bias=0., tuning_remaining=60)
    result = taste_analysis._compute_fingerprint(inputs)
    assert [row['name'] for row in result['families']] == ['jazz', 'bebop']
    assert [row['name'] for row in result['families'][0]['subgenres']] == ['swing']
    assert result['families'][0]['live'] > result['families'][0]['effective']
    assert result['families'][1]['pinned'] and result['has_steering']
    assert result['tuning_remaining'] == 60


def test_now_and_session_use_explicit_gates_windows_and_decay():
    now = 200000.
    evidence = layers.RecentEvidence({'fresh': now, 'old': now - 4 * 3600, 'outside': now - 25 * 3600},
        [{'mode_id': 1, 'centroid': np.array([1., 0.])},
         {'mode_id': 2, 'centroid': np.array([0., 1.])}], np.eye(2), {'fresh': 0, 'old': 1})
    assert layers.now_mode_mix(evidence, now, window_h=1, min_events=2)[:2] == (None, 0)
    assert layers.now_mode_mix(evidence, now, window_h=6, min_events=2)[:2] == ({1: .5, 2: .5}, 2)
    shares, count, _ = layers.session_mode_mix(evidence, now, min_events=2, halflife_h=4)
    assert count == 2 and shares == pytest.approx({1: 2 / 3, 2: 1 / 3})
    coverage = layers.evidence_coverage(evidence, now, window_h=1)
    assert coverage['now']['total'] == 1 and coverage['session']['total'] == 2


def test_transient_decay_preserves_unknown_denominator_and_negative_artist_safety():
    now = 86400.
    facets = transient.facets_from_metadata(['a', 'b', 'unknown'], {'a': 'Jazz'},
        {'b': '1990'}, {'a': 'artist', 'b': 'skipped artist'}, {'Jazz': ('jazz', 'bebop')})
    contributions = transient.signed_contributions(now, [(0, 2., ['a', 'a', 'unknown'])],
        [], [], [('b', now)], play_w=1., like_w=1., skip_w=.5,
        play_hl=1., mood_hl=1., like_hl=1., skip_hl=1.)
    leans = transient.facet_leans_from_inputs(contributions, facets, [({'jazz'}, .4), ({'jazz'}, .2)])
    assert leans == pytest.approx({'genre:jazz': .9, 'genre:bebop': .5,
                                 'artist:artist': .5, 'era:1990': -.5})
    assert transient.play_leans_from_inputs([('a', 0), ('unknown', now)], facets, now,
        weight=.8, half_life_d=1) == pytest.approx({'genre:jazz': .4, 'genre:bebop': .4, 'artist:artist': .4})
    matrix = np.array([[2., 0.], [0., 0.]])
    tilt = transient.tilt_from_inputs(now, matrix, {'a': 0, 'zero': 1}, [],
        [('a', 0), ('zero', now), ('missing', now)], [], [], mood_hl=1.,
        play_hl=1., play_w=.8, like_hl=1., like_w=1., skip_hl=1., skip_w=1.)
    np.testing.assert_allclose(tilt, [.5, 0.])


def test_detached_walk_conserves_mass_including_isolated_tracks():
    graph = ppr.transition_from_baskets([['a', 'b'], ['isolated']])
    _, transition, index = graph
    ranks = ppr.ppr_rank(transition, [index['isolated']], iters=100)
    assert ranks.sum() == pytest.approx(1.)
    assert ranks[index['isolated']] == pytest.approx((1 - .85) / (1 - .85 / 3))
    assert ranks[index['a']] == pytest.approx(ranks[index['b']])
    assert ppr.rankings_from_members({'empty': ['missing']}, graph,
        alpha=.85, iters=10, tol=0., depth=3) == {'empty': []}


def test_mood_components_keep_missing_audio_neutral_and_do_not_renormalize_decay():
    matrix = np.array([[2., 0.], [0., 0.]])
    result = scoring.mood_components_from_inputs([.2, .4], matrix, np.array([.5, 0.]),
        recent_weight=.6, audio_boost=None, audio_weight=1.)
    np.testing.assert_allclose(result['combined'], [.2 + .6 * .5, .4])
    assert score_weights.discovery_multiplier(0., 2., 2.) is None
    assert graduation.mood_contributions(['a', 'a', 'unknown'], {'genre:jazz': ['a']}, 2.) == {'genre:jazz': 1.}
    assert graduation.mood_contributions(['a'], {'genre:jazz': ['a']}, -2.) == {}
    assert graduation.migrated_lean(1.5, 1., 1.1) * 1.1 == pytest.approx(1.5)


def preparation_inputs():
    content = content_model.ContentInputs(['a', 'b'], {'a': ('Jazz', 1960), 'b': ('Rock', 1990)}, {})
    return model_calculations.PreparationInputs(dim=2, baskets=[['a', 'b']], weights=None,
        recording_fit=None, artist_fit=None,
        content=content, previous={'model': None, 'inputs': None, 'revision': '', 'library': [], 'discovered': []},
        discoveries=[], axes={'Jazz': ('jazz', None), 'Rock': ('rock', None)},
        artist_profiles={}, artist_baskets=[], track_count=0)


def test_model_fingerprints_chain_through_new_content_and_reuse_unchanged_fits():
    captured = preparation_inputs()
    first = model_calculations.calculate(captured, 100, new_generation=lambda: 'first')
    recording = first['recording']
    reference = {'model': recording.encoder, 'inputs': recording.input_fingerprint,
        'revision': recording.genre_revision, 'library': first['vectors']['rec_content_vectors'],
        'discovered': first['vectors']['rec_discovered_content_vectors'], 'generation': 'first'}
    fitted = replace(captured, previous=reference, recording_fit=recording.fit_fingerprint,
                     artist_fit=first['artist'].fit_fingerprint)
    assert model_calculations.calculate(fitted, 101)['vectors'] == {}
    # A change in canonical artist credits does not require a recording refit.
    baskets = [[f'artist-{i}', f'artist-{(i + 1) % 60}'] for i in range(60)]
    artists = model_calculations.calculate(replace(fitted, artist_baskets=baskets), 101)
    assert 'rec_vectors' not in artists['vectors']
    assert artists['artist'].fit_fingerprint != fitted.artist_fit
    rows = artists['vectors']['rec_artist_vectors']
    assert len(rows) == 60
    assert all(len(vector) == 48 * np.dtype(np.float32).itemsize for _, vector in rows)
    tracks = model_calculations.calculate(replace(fitted, dim=3), 101)
    assert 'rec_vectors' in tracks['vectors']
    assert 'rec_artist_vectors' not in tracks['vectors']
    modified = replace(fitted, content=content_model.ContentInputs(['a', 'b'],
        {'a': ('Jazz', 1960), 'b': ('Jazz', 1990)}, {}))
    changed = model_calculations.calculate(modified, 102, new_generation=lambda: 'changed')
    assert 'rec_vectors' not in changed['vectors']
    assert changed['recording'].input_fingerprint != recording.input_fingerprint
    assert changed['recording'].generation == 'changed'
    assert changed['vectors']['rec_content_vectors'] != first['vectors']['rec_content_vectors']
    assert 'modes' not in changed and 'settings' not in changed


def test_detached_budget_rejection_precedes_numerical_fitting(monkeypatch):
    from yt_playlist.rec import embedding_training
    fit = Mock(side_effect=AssertionError('unadmitted fit'))
    monkeypatch.setattr(embedding_training, 'build_vectors_from_baskets', fit)
    with pytest.raises(model_calculations.MemoryBudgetExceeded):
        model_calculations.calculate(preparation_inputs(), 100, memory_bytes=1)
    fit.assert_not_called()


def test_musical_profiles_require_admitted_inputs_and_keep_unknown_explicit():
    rows = [('missing', 0, json.dumps({'library': None, 'discovered': None}), None, True)]
    assert musical_preparation.recordings(rows, inputs={})[0][1] is None
    with pytest.raises(TypeError):
        musical_preparation.recordings(rows)


def test_detached_evaluation_retains_missing_and_causal_boundaries(monkeypatch):
    from yt_playlist.rec import embedding_training
    keys = ['before', 'organic', 'generated']
    monkeypatch.setattr(embedding_training, 'build_vectors_from_baskets',
                        lambda *args, **kw: (keys, np.array([[1., 0.], [1., .1], [0., 1.]])))
    result = eval_recs.causal_recall(baskets=[keys], coverage={'source': 'captured'}, weights=None,
        before={'before'}, after={'organic', 'generated'}, generated={'generated'},
        cutoff=100, end=200, k=1, dim=2)
    assert result['trials'] == result['hits'] == result['generated_excluded'] == 1
    assert result['recall'] == 1.
    assert eval_recs.holdout_window((None, None)) == 1
    assert eval_recs.projection_from_inputs(((keys, None, {}), {}, {}))['reason'] == 'No reference embedding'


def test_candidate_selection_handoff_passes_identity_groups_policy_and_revision():
    context = candidate_policy.SelectionInputs(memberships={'cover': frozenset({'work'})},
        destination_exclusions=frozenset({'saved'}), playlist_policy={},
        revision='groups-and-policy:7')
    policy = Mock(return_value=['cover'])
    assert candidate_policy.select_candidates(['saved', 'cover'], context, policy=policy) == ['cover']
    policy.assert_called_once_with(['saved', 'cover'], context)
