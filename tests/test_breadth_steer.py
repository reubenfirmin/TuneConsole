"""Interactive Breadth control (#7): the breadth bias tilts the feed's genre spread.

The bias in [-1, +1] reshapes how much each genre family contributes to the feed:
  +1 (eclectic) flattens toward uniform  -> rarer families surface more
  -1 (focused)  concentrates on dominant -> your top families dominate
   0 (neutral)  no change at all

These first tests pin the pure math kernel `_breadth_factors`; later tests wire it into
`_axis_weights_for` and the route/UI.
"""
import pytest

from tests.repository_mock_support import no_database, transient_repository_store
from yt_playlist.rec import score_weights, rec_params
from yt_playlist.util.matching import identity_key


@pytest.fixture
def breadth_store(no_database):
    """An 8:2 listening distribution and one candidate from each genre family."""
    kt, kj = identity_key('T0', 'DJ'), identity_key('J0', 'Sax')
    store = transient_repository_store(
        rec_query={'genre_play_distribution': {'Techno': 8, 'Jazz': 2},
                   'track_genres': {kt: 'Techno', kj: 'Jazz'},
                   'track_decades': {}, 'track_artists': {kt: 'DJ', kj: 'Sax'},
                   'track_popularity': {}},
        genres={'feature_axes': {'Techno': ('techno', None), 'Jazz': ('jazz', None)}},
    )
    return store, kt, kj


def test_neutral_bias_produces_no_tilt():
    """Center detent = exactly today's behavior: no per-family multipliers at all."""
    shares = {"Techno": 0.8, "Jazz": 0.2}
    assert score_weights._breadth_factors(shares, bias=0.0, gain=1.0) == {}


def test_eclectic_boosts_rare_family_over_dominant():
    """Dragging toward eclectic favors your under-represented families and damps your dominant one."""
    shares = {"Techno": 0.8, "Jazz": 0.2}      # Techno dominant, Jazz rare
    f = score_weights._breadth_factors(shares, bias=1.0, gain=1.0)
    assert f["Jazz"] > 1.0 > f["Techno"]       # rare lifted above neutral, dominant pushed below


def test_focused_boosts_dominant_family_over_rare():
    """Dragging toward focused is the mirror image: concentrate on your top families."""
    shares = {"Techno": 0.8, "Jazz": 0.2}
    f = score_weights._breadth_factors(shares, bias=-1.0, gain=1.0)
    assert f["Techno"] > 1.0 > f["Jazz"]


def test_single_family_library_has_nothing_to_redistribute():
    """One family (or none) -> no spread to tilt -> empty factors regardless of bias."""
    assert score_weights._breadth_factors({"Techno": 1.0}, bias=1.0, gain=1.0) == {}
    assert score_weights._breadth_factors({}, bias=1.0, gain=1.0) == {}


def test_factors_are_clamped_to_a_sane_range():
    """A vanishingly rare family must not explode into an unbounded multiplier."""
    shares = {"Pop": 0.999, "Opera": 0.001}    # Opera ~ 0 share -> raw factor would blow up
    f = score_weights._breadth_factors(shares, bias=1.0, gain=1.0)
    assert f["Opera"] <= 4.0                    # clamped at the ceiling


# --- wiring into the live re-rank path (_axis_weights_for) -------------------------------------


def test_eclectic_bias_ranks_rare_family_above_dominant(breadth_store):
    """Through the real re-rank hook: eclectic lifts Jazz over Techno."""
    store, kt, kj = breadth_store
    # No genre sliders are active: breadth must defeat the neutral early return.
    assert score_weights._axis_weights_for(store, [kt, kj], now=10.0) is None
    store.settings.get_setting.side_effect = {
        rec_params.SETTING_PREFIX + 'breadth_bias': '1.0'}.get
    mult = score_weights._axis_weights_for(store, [kt, kj], now=10.0)
    assert mult is not None and mult[kj] > mult[kt]


def test_focused_bias_ranks_dominant_family_above_rare(breadth_store):
    """The mirror: focused lifts Techno (dominant) over Jazz (rare)."""
    store, kt, kj = breadth_store
    store.settings.get_setting.side_effect = {
        rec_params.SETTING_PREFIX + 'breadth_bias': '-1.0'}.get
    mult = score_weights._axis_weights_for(store, [kt, kj], now=10.0)
    assert mult is not None and mult[kt] > mult[kj]


def test_neutral_breadth_bias_changes_nothing(breadth_store):
    """Default (0) bias keeps today's behavior: no weights/leans -> still None (no needless work)."""
    store, kt, kj = breadth_store
    assert score_weights._axis_weights_for(store, [kt, kj], now=10.0) is None
    store.rec_query.genre_play_distribution.assert_not_called()
