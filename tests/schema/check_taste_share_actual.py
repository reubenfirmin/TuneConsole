"""Exercise portable taste export against a private actual-library snapshot."""
from contextlib import closing
from time import perf_counter

import pytest
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database
from yt_playlist.core.store import Store
from yt_playlist.core.taste_share import GuestProfile, build_profile, decode_profile, encode_profile
from yt_playlist.core import updatecheck
from yt_playlist.web.app import create_app


def test_actual_library_share_roundtrip(monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        profile = build_profile(store, 1_800_000_000)
        restored = decode_profile(encode_profile(profile))
        assert restored['playlists']
        assert restored['liked_songs']
        assert restored['albums']
        assert restored['catalog']
        assert len(restored['catalog']) == len({song['key'] for song in restored['catalog']})
        guest = GuestProfile(restored)
        assert guest.ranked(limit=30)
        assert restored['groups']['members']
        app = create_app(store, lambda: {}, now_fn=lambda: 1_800_000_000,
                         background_work=False)
        app.state.ctx.guest_profile = guest
        with TestClient(app, base_url='http://127.0.0.1') as http:
            started = perf_counter()
            response = http.get('/share')
            elapsed = perf_counter() - started
            assert response.status_code == 200
            html = response.text
            assert html.count('data-play-video') <= 112  # Mix, stream and one catalog page only.
            assert html.count('data-collection-source') == len(restored['playlists']) + len(restored['albums']) + 1
            liked = http.get('/share/collection', params={'source': 'liked'})
            assert liked.status_code == 200
            assert liked.text.count('data-play-video') <= 100
            print(f'guest_page_seconds={elapsed:.3f} guest_page_bytes={len(response.content)} '
                  f'initial_song_buttons={html.count("data-play-video")} '
                  f'collection_count={html.count("data-collection-source")}')
        assert 'history' not in restored and 'credentials' not in restored
