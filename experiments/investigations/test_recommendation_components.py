"""Checks for the offline component comparisons. All inputs here are synthetic."""
import json

import numpy as np
import pytest

from yt_playlist.rec.radio_ranking import candidate_score

from .recommendation_metadata import normalize, unique
from .recommendation_neighbors import trials, unit
from .recommendation_ranking import comparison, percentile


def test_on_air_distinguishes_reversed_sequences_with_the_same_mean():
    def score(recent):
        return candidate_score({}, prior=0, recent=recent, target=None, feedback=[],
                               tuning={'comfort': 0}, breadth=.5, genre_bonus=0)

    assert score([.8, .2]) == pytest.approx(.18)
    assert score([.2, .8]) == pytest.approx(.095)


def test_missing_vectors_receive_no_bonus_and_ties_stay_tied():
    assert percentile([0., -1., 2., 2., 4.]) == pytest.approx([0., 0., .5, .5, 1.])
    assert unit(np.array([[0., 0.], [3., 4.]])) == pytest.approx(np.array([[0., 0.], [.6, .8]]))


def test_rank_comparison_counts_observed_outcomes_and_resamples_whole_days():
    rows = [('day1', ['LIKE', None, 'LIKE'], {'graph': [1, 1, 1], 'candidate': [1, 0, 1]}),
            ('day2', [None, 'LIKE'], {'graph': [1, 1], 'candidate': [1, 0]})]
    assert comparison(rows, 'candidate', 'DISLIKE') == {'n': 0}
    assert comparison(rows, 'candidate', 'LIKE') == {
        'n': 3, 'days': 2, 'percentile': .5, 'delta': 0., 'interval': [-.5, .25]}


def test_normalized_metadata_preserves_versions_and_abstains_on_ties():
    assert normalize('Café – live!') == 'cafe live'
    assert unique([]) is None
    assert unique([.5, .5]) is None
    assert unique([.5, .6]) == 1


def test_blind_trials_share_identical_neighbors_and_hide_methods(tmp_path):
    rows = [dict(id=i, audio=str(tmp_path / f'{i}.wav'), discovery=False) for i in range(3)]
    rankings = {'first_method': [1, 0, -1], 'second_method': [1, 0, -1], 'third_method': [2, -1, -1]}
    assert trials(tmp_path, rows, rankings) == 1
    html = (tmp_path / 'listen.html').read_text()
    assert all(name not in html for name in rankings)
    assert html.count('<audio') == 3
    trial, = json.loads((tmp_path / 'key.json').read_text())
    assert {row['id']: row['methods'] for row in trial['alternatives']} == {
        1: ['first_method', 'second_method'], 2: ['third_method']}
