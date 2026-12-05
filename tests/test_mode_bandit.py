"""Mode engagement evidence is attributed to the offered group."""
from tests.mode_fixtures import seed_modes

from yt_playlist.rec.mode_eval import mode_bandit_stats


def test_mode_bandit_counts_cutoffs_and_feedback_across_framings(store):
    s = store
    seed_modes(s,1,2)
    s.modes.log_impressions(100, [(0, 1), (1, 1)], 100.0)
    s.modes.log_impressions(101, [(0, 2)], 101.0)
    s.modes.log_pick(77, 1, 102.0)
    assert mode_bandit_stats(s) == {1: (1, 2), 2: (0, 1)}

    # The displayed menu cannot learn from its own later pick until rotation.
    s.modes.log_impressions(102, [('fresh', 1), ('explore', 2)], 110.0)
    s.modes.log_pick(78, 2, 111.0)
    assert mode_bandit_stats(s, before=s.modes.epoch_started_at(102)) == {1: (1, 2), 2: (0, 1)}
    assert mode_bandit_stats(s, before=s.modes.epoch_started_at(103)) == {1: (1, 3), 2: (1, 2)}

    # Choice counts pool the same group across Fresh, wheelhouse and Comfort.
    s.modes.log_impressions(103, [('wheelhouse', 1), ('explore', 2)], 120.0)
    s.modes.log_impressions(104, [('comfort', 1), ('explore', 2)], 130.0)
    assert mode_bandit_stats(s) == {1: (1, 5), 2: (1, 4)}
