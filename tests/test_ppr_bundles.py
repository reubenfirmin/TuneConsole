from dataclasses import replace

from yt_playlist.composition import mode_composition as ms
import pytest
from yt_playlist.rec import group_ranking, ppr
from tests.conftest import seed_catalog_track
from tests.group_support import publish_current as publish, recordings
from tests.recommendation_support import seed_library_favorites
from yt_playlist.repos import live_group_queries


def seed_items(store, keys):
    for key in keys:
        seed_catalog_track(store, key, 'T' + key, 'A' + key, video_id='v' + key, genre='House')
    seed_library_favorites(store, [{'key': key} for key in keys])


def test_prepare_stashes_ppr_order(monkeypatch, store):
    keys = ["k1", "k2"]
    seed_items(store, keys)
    corpus = recordings([('House', 1, .1), ('Metal', 1, .9)])
    publish(store, [replace(track, key=key) for track, key in zip(corpus, keys)])
    membership = live_group_queries.member_keys(store.conn)
    assert len(set(membership.values())) == 2
    monkeypatch.setattr(ppr, 'build_transition', lambda s: ppr.transition_from_baskets([keys]))
    ms.scheduled(store, 10)
    groups = group_ranking.GroupPass()
    while groups.run(store, 10):
        pass
    assert [row['key'] for row in store.recommendations.page('radio', 'all', 'membership')] == keys
    for key, group in membership.items():
        expected = [key, *[other for other in keys if other != key]]
        assert [row['key'] for row in store.recommendations.page('radio', group, 'ppr')] == expected


def test_prepare_ppr_failopen(monkeypatch, store):
    seed_items(store, ['k1'])
    track, = recordings([('House', 1, .1)])
    publish(store, [replace(track, key='k1')])

    def _boom(s, **kw):
        raise RuntimeError("ppr blew up")
    monkeypatch.setattr(ppr, "build_transition", _boom)

    ms.scheduled(store, 10)
    with pytest.raises(RuntimeError, match='ppr blew up'):
        group_ranking.GroupPass().run(store, 10)
    assert [row['key'] for row in store.recommendations.page('radio', 'all', 'membership')] == ['k1']
