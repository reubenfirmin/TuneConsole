"""Shared JSON decoding keeps profile copies bounded and independent."""
import json

import pytest

from yt_playlist.core import json_cache
from yt_playlist.core.activity import WorkClosing


def test_profile_free_v2_documents_are_detached_and_reject_dangling_references():
    value = {'tracks': [{'key': str(i), 'order': {'relax': [i, i / 1000]},
                         'supported': ['relax']} for i in range(2000)]}
    encoded = json_cache.encode(value)
    assert json.loads(encoded)[json_cache.MARKER] == json_cache.FORMAT
    first = json_cache.decode(encoded)
    first['tracks'][0]['order']['relax'].append('local edit')
    assert json_cache.decode(encoded) == value
    dangling = json.dumps({json_cache.MARKER: json_cache.FORMAT,
        'json': json_cache._pack('{"tracks":[{"musical":{"profile":0}}]}'),
        'profiles': json_cache._pack('[]')})
    with pytest.raises(ValueError, match='Invalid compressed recommendation cache profile'):
        json_cache.decode(dangling)


@pytest.mark.parametrize('group_pools', [False, True])
def test_logical_budget_counts_each_copy_and_keeps_exact_detached_profiles(group_pools):
    profile = {'captured': ['東京\\\"' * 300], 'provenance': {'source': 'original'}}
    tracks = [{'key': str(i), 'musical': profile, '東京\\\"': [None, False, True, 0, .1]}
              for i in range(100)]
    value = {'all': {'wheelhouse': tracks}, 'menus': [{'tracks': tracks[:3]}]}
    encoded = json_cache.encode(value, group_pools=group_pools)
    size = len(json.dumps(value, separators=(',', ':')).encode())
    with pytest.raises(ValueError, match='logical byte budget'):
        json_cache.decode(encoded, max_bytes=size - 1)
    restored = json_cache.decode(encoded, max_bytes=size)
    assert restored == value
    restored['all']['wheelhouse'][0]['musical']['captured'].append('local edit')
    assert restored['all']['wheelhouse'][1]['musical'] == profile
    assert restored['menus'][0]['tracks'][0]['musical'] == profile
    # A bounded consumer may select rows before reconstructing their evidence.
    selected = json_cache.decode(encoded, project=lambda body: body['menus'], max_bytes=20000)
    assert selected == value['menus']


def test_profile_reconstruction_is_cancellable_between_copies(monkeypatch):
    profile = json.dumps({'captured': [1, 2, 3]})
    body = [{'musical': {'profile': 0}} for _ in range(1000)]
    calls = 0

    def cancel():
        nonlocal calls
        calls += 1
        if calls == 20:
            raise WorkClosing('cancel reconstruction')

    monkeypatch.setattr(json_cache, 'check_cancellable_work', cancel)
    with pytest.raises(WorkClosing, match='cancel reconstruction'):
        json_cache._restore_profiles(body, [profile])
    assert calls == 20
