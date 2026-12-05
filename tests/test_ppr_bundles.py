from dataclasses import replace

from yt_playlist.rec import surfaces, ppr, mode_surfaces as ms
from tests.conftest import seed_catalog_track
from tests.group_support import publish_current as publish, recordings
from tests.recommendation_support import seed_library_favorites
from yt_playlist.repos import live_group_queries


def seed_items(store, keys):
    for key in keys:
        seed_catalog_track(store, key, 'T' + key, 'A' + key, video_id='v' + key, genre='House')
    seed_library_favorites(store, [{'key': key} for key in keys])


class _Item:
    def __init__(self, key):
        self.key = key; self.video_id = "v" + key; self.title = "T" + key; self.artist = "A" + key
        self.album = ""; self.thumbnail = None; self.plays = 0; self.reason = ""; self.lane = ""
        self.genre = "house"


def test_prepare_stashes_ppr_order(monkeypatch, store):
    keys = ["k1", "k2"]
    seed_items(store, keys)
    corpus = recordings([('House', 1, .1), ('Metal', 1, .9)])
    publish(store, [replace(track, key=key) for track, key in zip(corpus, keys)])
    membership = live_group_queries.member_keys(store.conn)
    assert len(set(membership.values())) == 2
    monkeypatch.setattr(ppr, 'build_transition', lambda s: ppr.transition_from_baskets([keys]))
    for fn in ("for_you", "explore_for_you", "comfort_listening"):
        monkeypatch.setattr(surfaces, fn, lambda s, n, limit=0, **kw: [_Item("k1"), _Item("k2")])
    monkeypatch.setattr(surfaces, "cold_candidates", lambda s, n, limit=None, **kw: [])
    payload = ms.prepare_bundles(store, now=10.0)
    assert 'group_generation' not in payload['_meta']
    assert not store.modes.list_modes()
    assert [row['key'] for row in payload['all']['wheelhouse']] == keys
    assert payload['_radio']['members']['all'] == keys
    for key, group in membership.items():
        assert group not in payload
        expected = [key, *[other for other in keys if other != key]]
        assert payload['_ppr'][group] == expected
        assert [row['key'] for row in store.recommendations.page('radio', group, 'ppr')] == expected


def test_prepare_ppr_failopen(monkeypatch, store):
    seed_items(store, ['k1'])
    track, = recordings([('House', 1, .1)])
    publish(store, [replace(track, key='k1')])
    for fn in ("for_you", "explore_for_you", "comfort_listening"):
        monkeypatch.setattr(surfaces, fn, lambda s, n, limit=0, **kw: [])
    monkeypatch.setattr(surfaces, "cold_candidates", lambda s, n, limit=None, **kw: [])

    def _boom(s, **kw):
        raise RuntimeError("ppr blew up")
    monkeypatch.setattr(ppr, "build_transition", _boom)

    payload = ms.prepare_bundles(store, now=10.0)      # must not raise
    assert payload["_ppr"] == {}
    assert payload['_radio']['members']['all'] == ['k1']
