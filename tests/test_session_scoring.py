import numpy as np
import pytest

from tests.repository_mock_support import no_database, repository_store
from yt_playlist.rec import rec_params, scoring


@pytest.fixture
def store(no_database):
    return repository_store(settings={'get_setting': None},
                            rec_model={'disliked_identity_keys': set()})


def test_only_recent_mood_and_audio_move_track_scores(monkeypatch, store):
    mood_tilt = np.array([0.0, 1.0], dtype=np.float64)
    monkeypatch.setattr(scoring.transient, "centroid_tilt", lambda s, now, V, idx: mood_tilt)
    audio_boost = np.array([0.2, -0.1], dtype=np.float64)
    monkeypatch.setattr(scoring, "_audio_tilt_boost",
                        lambda s, now, idx, **kwargs: audio_boost)

    V = np.array([[1.0, 2.0], [2.0, 1.0]], dtype=np.float64)
    idx = {"x": 0, "y": 1}
    base = np.array([0.1, 0.2])

    out = scoring._apply_mood(base.copy(), store, 0.0, V, idx)

    # Hand-computed via the pre-#88 formula: only the mood term and the (pre-existing) audio term.
    Vn = V / np.linalg.norm(V, axis=1, keepdims=True)
    w = rec_params.get_param(store, "audio_transient_w")
    expected = base + rec_params.get_param(store, 'mood_alpha') * (Vn @ mood_tilt) + w * audio_boost

    assert np.allclose(out, expected)


@pytest.mark.parametrize('influence', [0., .2, .8])
@pytest.mark.parametrize('content_only', [False, True])
def test_saved_recent_similarity_influence_only_scales_recent_track_component(monkeypatch, store,
                                                                            influence, content_only):
    store.settings.get_setting.side_effect = {
        rec_params.SETTING_PREFIX + 'mood_alpha': str(influence),
    }.get
    monkeypatch.setattr(scoring.transient, 'centroid_tilt', lambda *args: np.array([.5, 0.]))
    monkeypatch.setattr(scoring, '_audio_tilt_boost', lambda *args, **kwargs: np.array([.2, -.1]))

    result = scoring.personalized_track_components(store, None, np.eye(2), {'x': 0, 'y': 1}, 0.,
        content_only=content_only, content_listening=True)

    np.testing.assert_allclose(result['transient'], [.5 * influence, 0.])
    np.testing.assert_allclose(result['now'], [0., 0.])
    np.testing.assert_allclose(result['session'], [0., 0.])
    expected_audio = np.zeros(2) if content_only else np.array([.2, -.1]) * rec_params.get_param(store, 'audio_transient_w')
    np.testing.assert_allclose(result['audio'], expected_audio)
