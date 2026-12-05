from fastapi.testclient import TestClient
from tests.conftest import FakeClient, seed_catalog_track
from tests.group_support import publish_keyed
from yt_playlist.rec import group_serving
from yt_playlist.web.app import create_app


def _client(store, now=10_000.0):
    iid = store.accounts.upsert_account("main", None, True)
    fake = FakeClient()
    return TestClient(create_app(store, lambda: {iid: fake}, now_fn=lambda: now),
                      base_url="http://127.0.0.1")


def test_published_music_groups_appear_in_music_groups_tab(store):
    keys = [f'house {index}|artist {index}' for index in range(8)]
    for index, key in enumerate(keys):
        seed_catalog_track(store, key, f'House {index}', f'Artist {index}',
                           video_id=f'house-{index}', genre='House')
    publish_keyed(store, [('House', keys, .8)], now=9_000.0)
    group, = store.taste_groups.head()['groups']
    assert group_serving.view(store) is not None
    with _client(store) as c:
        profile = c.get("/taste/panels/profile")
        assert profile.status_code == 200
        group_panel = c.get("/taste/panels/groups")
        assert group_panel.status_code == 200
        assert f'data-group-id="{group["group_id"]}"' in group_panel.text
        assert f'<strong>{group["name"]}</strong>' in group_panel.text
        assert 'Tracks grouped' in group_panel.text
        assert '8' in group_panel.text


def test_taste_page_empty_modes_state(store):
    c = _client(store)
    r = c.get("/taste/panels/profile")
    assert r.status_code == 200
    assert "Music groups are still forming." in r.text
