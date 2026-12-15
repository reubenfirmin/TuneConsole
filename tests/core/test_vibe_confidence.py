"""Confidence influences ranking without becoming a song eligibility boundary."""
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.core import vibe_confidence as policy
from yt_playlist.rec import home_vibe


@pytest.mark.parametrize('strength', [0., .1, .5, 1.])
@pytest.mark.parametrize('variance', [0., .01, .1, .25])
def test_confidence_increases_with_evidence_and_decreases_with_disagreement(strength, variance):
    value = policy.confidence(strength, variance)
    assert 0 <= value <= 1
    assert policy.confidence(strength / 2, variance) <= value
    assert policy.confidence(strength, variance / 2) >= value


@pytest.mark.parametrize('strength,variance', [(None, 0), (1, None), (True, 0),
    (1, float('nan')), (float('inf'), 0), (-1, 0), (1, -1)])
def test_missing_or_invalid_confidence_is_unknown(strength, variance):
    assert policy.confidence(strength, variance) is None


@pytest.mark.parametrize('source', ['artist', 'artist_genre', 'genre', 'audio_measurement',
                                    'acousticbrainz_estimate'])
@pytest.mark.parametrize('variance', [None, 0., .01, .25])
def test_python_and_live_sql_rank_the_same_fit(source, variance):
    fit = {'score': .9, 'support': .6, 'source': source, 'variance': variance}
    with sqlite3.connect(':memory:') as conn:
        score = conn.execute(f'SELECT {policy.ranking_sql()} '
            'FROM (SELECT ? AS score,? AS support,? AS source,? AS variance) fit',
            tuple(fit.values())).fetchone()[0]
        certainty = conn.execute(f'SELECT {policy.confidence_sql()} '
            'FROM (SELECT ? AS score,? AS support,? AS source,? AS variance) fit',
            tuple(fit.values())).fetchone()[0]
    assert score == pytest.approx(policy.ranking_score(fit))
    expected = policy.fit_confidence(fit)
    assert certainty is None if expected is None else certainty == pytest.approx(expected)


@pytest.mark.parametrize('score', [.1, .9])
def test_known_audio_output_keeps_its_score_regardless_of_excerpt_coverage(score):
    fit = {'source': 'audio_measurement', 'score': score, 'support': 1 / 3}
    assert policy.fit_confidence(fit) == 1
    assert policy.ranking_score(fit) == score


def test_confidence_can_reverse_vibe_ranking_without_removing_uncertain_songs():
    def item(score, strength, variance):
        return {'musical': {'vibes': {'fits': {'relax': {
            'source': 'artist_genre', 'score': score, 'support': strength, 'variance': variance}}}}}
    reliable = item(.8, .9, 0.)
    uncertain = item(.95, .1, .1)
    conflict = item(1., .9, .25)
    assert home_vibe.affinity(reliable, 'relax') > home_vibe.affinity(uncertain, 'relax')
    assert home_vibe.affinity(conflict, 'relax') == .5
    assert home_vibe.affinity(uncertain, 'relax') is not None
    assert policy.fit_confidence({'source': 'artist', 'support': 1}) is None


@pytest.mark.parametrize('low', [False, True])
@pytest.mark.parametrize('source', ['audio_measurement', 'artist', 'acousticbrainz_estimate'])
@pytest.mark.parametrize('variance', [None, 0., .1])
def test_directional_evidence_matches_sql(low, source, variance):
    fit = {'score': .1, 'support': .7, 'source': source, 'variance': variance}
    with sqlite3.connect(':memory:') as conn:
        value = conn.execute(f'SELECT {policy.directional_sql(low=low)} '
            'FROM (SELECT ? AS score,? AS support,? AS source,? AS variance) fit',
            tuple(fit.values())).fetchone()[0]
    expected = policy.directional_score(fit, low=low)
    assert value is None if expected is None else value == pytest.approx(expected)


def test_low_score_needs_confidence_without_changing_the_score():
    weak = dict(score=.1, source='artist', support=.1, variance=0.)
    strong = {**weak, 'support': .9}
    assert policy.directional_score(strong, low=True) > policy.directional_score(weak, low=True)
    assert weak['score'] == strong['score'] == .1
    assert policy.directional_score({**weak, 'variance': .25}, low=True) == 0
