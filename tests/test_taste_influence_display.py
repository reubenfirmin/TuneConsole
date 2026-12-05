"""Explain unusually influential sources without assuming a playlist-based library."""
import numpy as np
import pytest

from yt_playlist.rec.taste_context import PlaylistTaste
from yt_playlist.rec.taste_display import playlist_influence_panel


def influence(weights, kind='playlist', top=8):
    taste = PlaylistTaste([f'Source {i}' for i in range(len(weights))],
                          np.eye(len(weights)), np.array(weights),
                          list(range(len(weights))) if kind == 'playlist' else [None] * len(weights))
    taste.sources = [{'kind': kind} for _ in weights]
    return playlist_influence_panel(taste, {}, {}, {}, top=top)


@pytest.mark.parametrize('weights', [[], [1.], [0., 0.], [.5, .5], [.1] * 10,
                                     [.3, .3, .3 + 1e-16]])
def test_no_influence_section_without_a_relative_difference(weights):
    panel = influence(weights)
    assert panel['show'] is False
    assert panel['contexts'] == panel['segments'] == []


@pytest.mark.parametrize('kind', ['playlist', 'album', 'radio', 'history'])
def test_highlights_do_not_depend_on_how_the_user_organizes_music(kind):
    panel = influence([.7, .2, .1], kind=kind)
    assert panel['show'] is True
    assert panel['average_share'] == '33.33%'
    assert panel['strongest_comparison'] == 'about 2.1× average'
    assert [(row['title'], row['percent_label']) for row in panel['contexts']] == [('Source 0', '70%')]
    assert panel['contexts'][0]['comparison'] == 'about 2.1× average'
    assert panel['top_count'] == 1
    assert panel['top_share'] == '70%'
    assert panel['other']['count'] == 2
    assert panel['other']['weight'] == pytest.approx(.3)


def test_zero_weight_sources_do_not_distort_the_average():
    panel = influence([.6, .4, 0.])
    assert panel['average_share'] == '50%'
    assert panel['strongest_comparison'] == 'about 1.2× average'
    assert panel['other']['count'] == 1


def test_small_real_differences_do_not_require_a_fixed_cutoff():
    panel = influence([.5001, .4999])
    assert panel['show'] is True
    assert panel['contexts'][0]['comparison'] == 'above average'
    assert panel['other']['count'] == 1


def test_display_limit_preserves_all_other_influence():
    panel = influence([.4, .3, .2, .1], top=1)
    assert panel['average_share'] == '25%'
    assert panel['contexts'][0]['comparison'] == 'about 1.6× average'
    assert panel['other']['count'] == 3
    assert panel['other']['weight'] == pytest.approx(.6)
    assert sum(row['weight'] for row in panel['segments']) == pytest.approx(1.)


@pytest.mark.parametrize('top, count, share', [(4, 4, '57.2%'), (8, 8, '88%'), (12, 9, '90.3%')])
def test_summary_covers_every_displayed_influence_before_rounding(top, count, share):
    # Nine above-average sources; the rest must remain in Other even when the
    # display limit is larger. Sum exact weights rather than rounded row labels.
    weights = [.2004, .1504, .1204, .1004, .0904, .0804, .0704, .0674, .0224] + [.002435] * 40
    panel = influence(weights, top=top)
    assert len(panel['contexts']) == panel['top_count'] == count
    assert panel['top_share'] == share
    assert panel['other']['weight'] + sum(row['weight'] for row in panel['contexts']) == pytest.approx(1.)
