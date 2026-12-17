"""Ranking contributions retain wall-clock decay in every vector space (#85, #45, #88)."""
import numpy as np
from tests.repository_mock_support import no_database, transient_store
import pytest

from yt_playlist.rec import rec_params, scoring, transient

DAY = 86400.0


@pytest.mark.parametrize("space", ["collaborative", "acoustic"])
@pytest.mark.parametrize("source", ["mood", "play", "like", "skip"])
def test_ranking_contribution_fades_by_source_half_life(transient_store, space, source):
    store = transient_store
    now = 1000 * DAY
    key = "song|artist"
    keys, vectors = [key, "other|artist"], np.eye(2, dtype=np.float32)
    rows = [(k, v.tobytes()) for k, v in zip(keys, vectors)]
    store.rec_model.content_generation.return_value = {'model': None, 'library': rows}
    store.rec_model.get_rec_content_vectors.return_value = rows
    store.settings.get_setting.side_effect = {
        rec_params.SETTING_PREFIX + 'session_alpha': '0',
        rec_params.SETTING_PREFIX + 'audio_transient_w': '0.3' if space == 'acoustic' else '0',
    }.get
    if source == "mood":
        store.rec_signals.recent_mood_events.return_value = [(now, 1, [key])]
    elif source == "play":
        store.history.recent_plays_with_ts.return_value = [(key, now)]
        store.history.listening_window_plays.side_effect = lambda cutoff, *args, **kwargs: (
            [{'identity_key': key, 'played_at': now}] if cutoff <= now else [])
    elif source == "like":
        store.rec_model.recent_liked_with_ts.side_effect = lambda *, since, until: (
            [(key, now)] if since <= now <= until else [])
    else:
        store.player_events.recent_skips_with_ts.side_effect = lambda cutoff: [(key, now)] if cutoff <= now else []

    # With acoustic scoring, zero collaborative rows isolate the real content-space producer.
    V = np.zeros_like(vectors) if space == "acoustic" else vectors
    idx = {k: i for i, k in enumerate(keys)}
    component = "audio" if space == "acoustic" else "transient"
    sign = -1 if source == "skip" else 1
    base = np.array([0.1, 0]) if source == "skip" else np.array([0, 0.1])
    half_life = rec_params.get_param(store, source + "_halflife_d")
    horizon = rec_params.get_param(store, 'recent_horizon_days')

    def components(age):
        return scoring._mood_components(base, store, now + age * DAY, V, idx)

    late_age = min(3 * half_life, horizon)
    fresh, half, late = (components(age) for age in (0, half_life, late_age))
    assert sign * fresh[component][0] > 0
    np.testing.assert_allclose(half[component], fresh[component] / 2)
    np.testing.assert_allclose(late[component], fresh[component] * 2 ** (-late_age / half_life))
    expired = components(horizon + 1 / DAY)
    np.testing.assert_array_equal(expired[component], np.zeros(2))
    if source == 'mood' and space == 'collaborative':
        # Retained #85 QA oracle: the ordinary default fades by at least eight
        # times within twenty-one days, even if a future default changes.
        assert components(21)['transient'][0] <= fresh['transient'][0] / 8 + 1e-9
    # With no new evidence, durable taste regains the lead instead of staying overridden forever.
    assert fresh["combined"].argmax() == (0 if sign > 0 else 1)
    assert expired["combined"].argmax() == (1 if sign > 0 else 0)


def test_missing_and_zero_vectors_do_not_dilute_bounded_tilt(transient_store):
    store = transient_store
    now = 1000 * DAY
    V = np.array([[1, 0], [0, 1], [0, 0]], dtype=np.float32)
    idx = {"a|x": 0, "b|y": 1, "zero|z": 2}
    store.rec_signals.recent_mood_events.return_value = [
        (now, 1, [key]) for key in ("a|x", "b|y", "missing|m", "zero|z")]
    fresh = transient.centroid_tilt(store, now, V, idx)
    np.testing.assert_allclose(fresh, [0.5, 0.5])
    assert np.linalg.norm(fresh) < 1  # disagreeing directions have less confidence
    half_life = rec_params.get_param(store, "mood_halflife_d")
    np.testing.assert_allclose(transient.centroid_tilt(store, now + half_life * DAY, V, idx),
                               fresh / 2)


def test_disabled_play_source_cannot_dilute_mood_signal(transient_store):
    store = transient_store
    store.settings.get_setting.side_effect = {rec_params.SETTING_PREFIX + 'play_transient_w': '0'}.get
    store.rec_signals.recent_mood_events.return_value = [(1000, 1, ['a|x'])]
    store.history.recent_plays_with_ts.return_value = [('b|y', 1000)]
    np.testing.assert_allclose(transient.centroid_tilt(
        store, 1000, np.eye(2), {"a|x": 0, "b|y": 1}), [1, 0])


def test_today_group_contribution_fades_then_resets_at_local_midnight(store):
    midnight = 1000 * DAY
    now = midnight + 3600
    iid = store.accounts.upsert_account("main", None, True)
    keys = ["a|x", "b|y", "other|z"]
    from yt_playlist.composition.listening_composition import layer_plays
    from yt_playlist.rec.group_viz import reading
    for index, key in enumerate(keys[:2], 1):
        assert store.history.record_play_event(iid, key, f'v{index}', midnight + index * 60,
                                               source_timezone='UTC')
    rec_params.set_param(store, "now_min_events", 2)
    rec_params.set_param(store, "session_halflife_h", 4)

    def influence(at):
        shares, _, _ = reading(at, layer_plays(store, at).today, dict.fromkeys(keys, 'jazz'),
                               rec_params.get_param(store, 'now_min_events'),
                               half=rec_params.get_param(store, 'session_halflife_h'))
        return shares.get('jazz', 0.)

    fresh = influence(now)
    assert fresh > 0
    for hours, divisor in ((4, 2), (12, 8)):
        assert influence(now + hours * 3600) == pytest.approx(fresh / divisor)
    assert influence(midnight + DAY - 1) > 0
    assert influence(midnight + DAY) == 0
