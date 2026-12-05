"""On Air keeps crossing support through prepared-input capture and traversal."""
import pytest

from tests.radio_candidate_support import intensity_inputs
from yt_playlist.rec.radio_candidates import RadioCandidates


def test_routes_keep_weak_crossings_but_prefer_supported_neighbours(intensity_inputs, monkeypatch):
    monkeypatch.setattr(RadioCandidates, '_group_connections',
        lambda _self, mode: {'1': {'2': .995 * .195, '3': .8 * .9}}.get(mode, {}))
    candidates = RadioCandidates(intensity_inputs.store, 1000)
    try:
        assert candidates._neighbours('1')[:2] == ['3', '2']
        assert candidates._group_affinity('1', '2') == pytest.approx(.995 * .195)
        assert candidates._track_group_priority('1', '3', True) < candidates._track_group_priority('1', '2', True)
        # A contrasting route uses the same supported connection in reverse.
        assert candidates._track_group_priority('1', '2', False) < candidates._track_group_priority('1', '3', False)
        # Current listening remains an independent steering input.
        previous = candidates._track_group_priority('1', '2', True)
        candidates.now_gain = 10
        candidates.now_posterior = {'2': 1.}
        candidates._neighbour_graph()
        assert candidates._track_group_priority('1', '2', True) < previous
        assert '2' in candidates._neighbours('1')
    finally:
        candidates.close()
