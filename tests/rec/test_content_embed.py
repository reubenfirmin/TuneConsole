import numpy as np
from types import SimpleNamespace
from yt_playlist.rec import content_model, embedding_vectors as vectors, musical_profiles


class FakeDao:
    def __init__(self, content, audio=None, *, profiles=None):
        self._c = content
        self._a = audio or {}
        self._profiles = profiles or {}
        self.musical_profiles = SimpleNamespace(
            profile_pages=lambda keys: [{key: self._profiles[key] for key in keys if key in self._profiles}])

    @property
    def rec_query(self):
        return self

    def library_keys(self):
        return set(self._c) | set(self._a) | set(self._profiles)

    def track_content(self):
        return self._c

    def track_audio_features(self):
        return self._a


def test_content_features_tokens(monkeypatch):
    # techno → family techno; 1995 → decade 1990
    content = {"s|a": ("Techno", "1995"), "t|b": ("Deep House", "2001"), "u|c": ("Techno", None)}
    feats, rows = content_model.content_features(content)
    assert "fam:techno" in feats          # genre-family token present
    assert any(t.startswith("dec:1990") for t in feats)
    rowmap = dict(rows)
    assert rowmap["u|c"]                   # techno-only track still has the family feature
    # the two techno tracks share their family column
    fam_col = feats["fam:techno"]
    assert fam_col in rowmap["s|a"] and fam_col in rowmap["u|c"]


def test_build_content_vectors_normalized_and_filtered():
    content = {"s|a": ("Techno", "1995"), "t|b": ("Techno", "1990")}
    s = FakeDao(content)
    keys, V, _ = content_model.build_library_content(vectors.content_inputs(s))
    assert set(keys) == {"s|a", "t|b"}
    norms = np.linalg.norm(V, axis=1)
    assert np.allclose(norms, 1.0)         # L2-normalized
    # same family + same decade, no audio ⇒ identical vectors ⇒ cosine 1.0
    assert float(V[0] @ V[1]) > 0.99


def test_build_content_vectors_excludes_untagged():
    s = FakeDao({})   # no genre, no audio anywhere
    keys, V, _ = content_model.build_library_content(vectors.content_inputs(s))
    assert keys == [] and V.shape[0] == 0


def test_audio_features_sharpen_within_genre():
    """Tracks with similar measured intensity and tempo stay close within one genre."""
    content = {k: ("Techno", "2000") for k in ("hi1", "hi2", "lo")}
    measurements = {
        "hi1": {"intensity": 0.95, "bpm": 150.0, "danceability": 0.9},
        "hi2": {"intensity": 0.92, "bpm": 148.0, "danceability": 0.88},
        "lo": {"intensity": 0.10, "bpm": 90.0, "danceability": 0.2},
    }
    profiles = {key: musical_profiles.resolve([], overrides=values)
                for key, values in measurements.items()}
    s = FakeDao(content, profiles=profiles)
    keys, V, _ = content_model.build_library_content(vectors.content_inputs(s))
    idx = {k: i for i, k in enumerate(keys)}
    sim_hi = float(V[idx["hi1"]] @ V[idx["hi2"]])
    sim_cross = float(V[idx["hi1"]] @ V[idx["lo"]])
    assert sim_hi > sim_cross               # audio pulls the two high-energy tracks together


def test_track_with_audio_but_no_genre_is_included():
    """A sparse audio-only track keeps an evidence-weighted content vector."""
    content = {"g1": ("Techno", "2000"), "g2": ("Techno", "2000")}
    measurements = {"g1": {"intensity": 0.9, "bpm": 150.0},
                    "g2": {"intensity": 0.85, "bpm": 145.0},
                    "x": {"intensity": 0.88, "bpm": 148.0}}
    profiles = {key: musical_profiles.resolve([], overrides=values)
                for key, values in measurements.items()}
    s = FakeDao(content, profiles=profiles)
    inputs = vectors.content_inputs(s)
    keys, V, _ = content_model.build_library_content(inputs)
    assert "x" in keys
    assert 0 < np.linalg.norm(V[keys.index("x")]) < 1
    previous = content_model.build_content_model(inputs.content, inputs.audio,
        policy=inputs.policy.replace('content-character-2/', 'content-character-1/'))
    legacy = content_model.encode_content(previous, None, None, inputs.audio['x'])
    assert np.isclose(np.linalg.norm(legacy), 1.)


def test_music_scale_is_a_categorical_feature():
    """Two same-genre tracks in the same musical scale are pulled closer than opposite scales."""
    content = {k: ("Techno", "2000") for k in ("m1", "m2", "maj")}
    audio = {"m1": {"music_scale": "minor"}, "m2": {"music_scale": "minor"},
             "maj": {"music_scale": "major"}}
    s = FakeDao(content, audio)
    keys, V, _ = content_model.build_library_content(vectors.content_inputs(s))
    idx = {k: i for i, k in enumerate(keys)}
    assert float(V[idx["m1"]] @ V[idx["m2"]]) > float(V[idx["m1"]] @ V[idx["maj"]])


def test_detached_genre_axes_override_builtin_meanings_and_keep_ambiguity():
    inputs = content_model.ContentInputs(['a', 'b'],
        {'a': ('Techno', None), 'b': ('ambiguous', None)}, {})
    axes = {'Techno': ('jazz', 'custom-techno'), 'ambiguous': ('other:ambiguous', None)}
    keys, matrix, model = content_model.build_library_content(inputs, genre_axes=axes)
    assert set(model['cat']) == {'fam:jazz', 'sub:custom-techno', 'fam:other:ambiguous'}
    assert keys == ['a', 'b'] and np.allclose(np.linalg.norm(matrix, axis=1), 1)
    assert np.array_equal(content_model.encode_content(model, 'Techno', None, {}, genre_axes=axes), matrix[0])
    changed = {**axes, 'Techno': ('rock', 'custom-techno')}
    assert content_model.input_fingerprint(inputs, genre_axes=axes) != content_model.input_fingerprint(inputs, genre_axes=changed)
