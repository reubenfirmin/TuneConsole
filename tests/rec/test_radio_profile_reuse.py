"""Planning can reuse unchanged profiles without sharing mutable choice metadata."""
from types import SimpleNamespace

from yt_playlist.rec.radio_candidates import RadioCandidates


def test_unchanged_profile_keeps_choice_metadata_and_changed_profile_is_detached():
    profiles = {'song': {'dimensions': {'intensity': {'value': .2}}}}
    candidates = SimpleNamespace(read_store=None,
        prepared=SimpleNamespace(track_facts=lambda _name, _keys, _load: profiles))
    first, second = {'key': 'song'}, {'key': 'song'}
    assert RadioCandidates._energy(candidates, [first, second])
    assert first['musical'] == second['musical'] == profiles['song']
    assert first['musical'] is not second['musical']
    assert first['musical'] is not profiles['song']
    original = first['musical']
    assert not RadioCandidates._energy(candidates, [first])
    assert first['musical'] is original

    profiles['song']['dimensions']['intensity']['value'] = .8
    assert first['musical']['dimensions']['intensity']['value'] == .2
    assert RadioCandidates._energy(candidates, [first])
    assert first['musical']['dimensions']['intensity']['value'] == .8
    assert second['musical']['dimensions']['intensity']['value'] == .2

    profiles.clear()
    assert RadioCandidates._energy(candidates, [first])
    assert first['musical'] is None
