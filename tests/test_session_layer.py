"""Tests for #88 session_tilt layer."""
from yt_playlist.core import sqlite as sqlite3
from unittest.mock import Mock

import numpy as np
import pytest

from yt_playlist.composition import listening_composition as layers


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Session arithmetic consumes repository results without SQLite')
    monkeypatch.setattr(sqlite3, 'connect', forbidden)


def inputs(plays=(), *, min_events=2, radio=()):
    store = Mock(spec_set=['settings', 'history', 'rec_eligibility', 'playlists', 'player_events',
                           'transient_radio_playlists', 'memoized_read', 'rec_proposals'])
    store.rec_proposals.get_proposals.return_value = {}
    store.memoized_read.side_effect = lambda name, read: read()
    store.settings = Mock(spec_set=['get_setting'])
    store.settings.get_setting.side_effect = {
        'rec_param:now_min_events': str(min_events), 'rec_param:session_halflife_h': '4'}.get
    store.history = Mock(spec_set=['listening_window_plays', 'listening_calendars', 'live_play_activity'])
    store.history.listening_calendars.return_value = {None: 'UTC'}
    store.history.live_play_activity.return_value = []
    store.player_events = Mock(spec_set=['playback_activity', 'completion_events', 'latest_id'])
    store.player_events.latest_id.return_value = 0
    store.player_events.playback_activity.return_value = []
    store.player_events.completion_events.return_value = []
    store.history.listening_window_plays.return_value = [
        {'identity_key': key, 'played_at': at} for key, at in plays]
    store.rec_eligibility = Mock(spec_set=['generated_only_keys'])
    store.rec_eligibility.generated_only_keys.return_value = set()
    store.playlists = Mock(spec_set=['radio_playlist_ids'])
    store.playlists.radio_playlist_ids.return_value = list(radio)
    store.transient_radio_playlists = set()
    return store


def test_hour_old_play_dominates_12h_old_at_hl4h():
    """At session_halflife=4h, an hour-old play should contribute more weight than a 12-hour-old one,
    so the tilt vector should be closer to the fresh play's direction. Weight ratio:
    decay_weight(3600, 4/24) / decay_weight(43200, 4/24) = 0.5**(1/4) / 0.5**(3) ≈ 6.73"""
    # Create two distinct test vectors: one pointing along [1, 0] and another along [0, 1]
    # (will embed them in the full space by padding with zeros)
    v1_raw = np.array([1.0, 0.0], dtype=np.float64)
    v2_raw = np.array([0.0, 1.0], dtype=np.float64)

    # Create content vectors and indices
    V = np.zeros((2, 2), dtype=np.float64)
    V[0] = v1_raw
    V[1] = v2_raw
    idx = {"track1|artist1": 0, "track2|artist2": 1}

    now = 150000.0
    # Record two plays at different ages
    store = inputs([
        ("track1|artist1", now - 3600.0),    # 1 hour old
        ("track2|artist2", now - 43200.0),   # 12 hours old
    ])

    tilt = layers.session_tilt(store, now, V, idx)
    assert tilt is not None, "tilt should not be None with 2 contributing plays"

    # The tilt should be closer to v1 (1-hour-old) than v2 (12-hour-old)
    # Cosine similarity with v1: closer to 1.0 means more aligned
    cos_v1 = np.dot(tilt, v1_raw / np.linalg.norm(v1_raw))
    cos_v2 = np.dot(tilt, v2_raw / np.linalg.norm(v2_raw))

    assert cos_v1 > cos_v2, f"Tilt should be closer to fresh play (cos_v1={cos_v1:.4f}) than stale (cos_v2={cos_v2:.4f})"

    # Verify approximate weight ratio
    from yt_playlist.rec.transient import decay_weight
    w1 = decay_weight(3600.0, 4.0 / 24.0)
    w12 = decay_weight(43200.0, 4.0 / 24.0)
    ratio = w1 / w12
    expected_ratio = 0.5 ** (1.0 / 4.0) / 0.5 ** (12.0 / 4.0)
    assert abs(ratio - expected_ratio) < 0.001, f"Weight ratio {ratio} should match expected {expected_ratio}"
    np.testing.assert_allclose(tilt, [0.5 ** .25 / 2, 0.5 ** 3 / 2])


def test_quiet_store_returns_none():
    """When there are no play events in the last 24 hours, session_tilt returns None."""
    V = np.ones((10, 5), dtype=np.float64)
    idx = {f"track{i}|artist{i}": i for i in range(10)}

    now = 1000000.0
    # No plays recorded
    store = inputs()

    tilt = layers.session_tilt(store, now, V, idx)
    assert tilt is None, "tilt should be None when no plays in the window"


def test_keys_absent_from_idx_do_not_contribute():
    """Keys in play_events that are absent from idx should not contribute to tilt or count toward gate."""
    V = np.eye(3, dtype=np.float64)
    idx = {"track0|artist0": 0, "track1|artist1": 1}  # Only 2 keys in idx

    now = 1000000.0
    # Record 3 plays: 2 in idx, 1 absent
    store = inputs([
        ("track0|artist0", now - 3600.0),
        ("track1|artist1", now - 7200.0),
        ("track2|artist2", now - 10800.0),  # This key is NOT in idx
    ])

    tilt = layers.session_tilt(store, now, V, idx)
    # With gate=2 and only 2 contributing keys, this should succeed
    assert tilt is not None, "tilt should not be None with 2 contributing keys (absent key should not count)"

    # Now test that the absent key doesn't contribute: if we raise the gate to 3,
    # it should fail because only 2 keys are in idx
    store.settings.get_setting.side_effect = {
        'rec_param:now_min_events': '3', 'rec_param:session_halflife_h': '4'}.get
    tilt = layers.session_tilt(store, now, V, idx)
    assert tilt is None, "tilt should be None when gate=3 but only 2 keys are in idx"


def test_session_tilt_drops_radio_starts_without_completion():
    store = inputs(radio=['PLRADIO', 'PLRADIO_A'])

    store.history.listening_window_plays.return_value = [
        {'id': 1, 'account_id': 1, 'identity_key': 'x', 'video_id': 'vx', 'played_at': 990.,
         'playlist_ytm_id': 'PLRADIO', 'live': True, 'track_duration': 180.},
        {'id': 2, 'account_id': 1, 'identity_key': 'y', 'video_id': 'vy', 'played_at': 995.,
         'playlist_ytm_id': 'RDAMPLPLRADIO_A', 'live': True, 'track_duration': 180.},
    ]

    assert layers.session_tilt(store, 1000., np.eye(2), {'x': 0, 'y': 1}) is None
    store.history.listening_window_plays.assert_called_once_with(0., 1000.)


def test_zero_norm_contribution_returns_none():
    """When a key's vector has zero norm, it should be skipped. If all vectors are zero-norm,
    the result should be None."""
    # Create vectors with zero norm
    V = np.zeros((3, 4), dtype=np.float64)
    idx = {f"track{i}|artist{i}": i for i in range(3)}

    now = 1000000.0
    store = inputs([
        ("track0|artist0", now - 3600.0),
        ("track1|artist1", now - 7200.0),
        ("track2|artist2", now - 10800.0),
    ])

    tilt = layers.session_tilt(store, now, V, idx)
    # All vectors are zero-norm, so accumulation is zero -> None
    assert tilt is None, "tilt should be None when all contributing vectors are zero-norm"
