"""Group preparation preserves source identity and recording-specific corrections."""
from copy import deepcopy
from types import SimpleNamespace

from yt_playlist.rec import group_graph, group_similarity, musical_profiles


def test_shared_sources_normalize_once_without_merging_distinct_heads(monkeypatch):
    def source(bpm):
        return musical_profiles.source_profile({
            'provider': 'fixture', 'scope': 'recording', 'entity_id': 'same-label',
            'observations': {'bpm': {'value': bpm, 'provenance': {}}}})

    first, second, current = source(100), source(200), source(150)
    first['version'] = second['version'] = 'earlier'
    inputs = {'a': ([first], {}, False), 'b': ([first], {'bpm': None}, False),
              'c': ([second], {}, False), 'd': ([current], {}, False), 'empty': ([], {}, False)}
    original = deepcopy(inputs)
    features = {'genre': None, 'year': None, 'audio': {}}
    expected = {}
    for key, (native, overrides, _cut) in inputs.items():
        profile = musical_profiles.resolve([musical_profiles.source_profile(s) for s in native],
                                           overrides=overrides)
        expected[key] = group_similarity.recording(key, features, profile, genre_axes={None: ('', None)})
    library = {key: (i, None) for i, key in enumerate(inputs)}
    reader = SimpleNamespace(conn=object(),
        taste_groups=SimpleNamespace(corpus=lambda: [(key, {'library': features}) for key in inputs]),
        musical_profiles=SimpleNamespace(library_recording_inputs=lambda: inputs),
        genres=SimpleNamespace(feature_axes=lambda _genres: {}),
        rec_evidence=SimpleNamespace(_excluded_playlists=lambda: (), repository=SimpleNamespace(
            album_memberships=lambda: (), playlist_memberships=lambda **_kw: ())))
    monkeypatch.setattr(group_graph.group_neighbor_inputs, 'library_identity_artists', lambda _conn: library)
    monkeypatch.setattr(group_graph.group_neighbor_inputs, 'measured_vibe_fits', lambda _conn, _ids: {})
    calls, normalize = [], musical_profiles.source_profile

    def counted(value):
        calls.append(id(value))
        return normalize(value)

    monkeypatch.setattr(musical_profiles, 'source_profile', counted)
    rows, found_library = group_graph._evidence(reader)

    assert {row.sound.key: row.sound for row in rows} == expected
    assert found_library == library
    assert calls == [id(first), id(second)]
    assert inputs == original
