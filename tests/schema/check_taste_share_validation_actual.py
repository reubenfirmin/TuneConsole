"""Exercise the import boundary with a complete private-library share."""
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from tests.library_image.fixtures import managed_database
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.core.taste_share import build_profile, encode_profile
from yt_playlist.web.app import create_app


def test_invalid_share_keeps_current_guest_on_actual_library(monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        shared = build_profile(store, 1_800_000_000)
        assert shared['catalog']
        key = shared['catalog'][0]['key']
        malformed = [
            {**shared, 'version_groups': {key: 17}},
            {**shared, 'vibes': {key: {'relax': '0.8'}}},
            {**shared, 'catalog': [{**shared['catalog'][0], 'artist_ids': 17}, *shared['catalog'][1:]]},
            {**shared, 'taste': {**shared['taste'], 'muted_artists': [None]}},
        ]
        app = create_app(store, lambda: {}, now_fn=lambda: 1_800_000_000, background_work=False)

        class Player:
            async def play(self, entries):
                self.entries = entries
                return {'status': 'playing'}

        player = Player()
        app.state.ctx.music_player = player
        with TestClient(app, base_url='http://127.0.0.1') as http:
            assert http.post('/share/open', files={
                'file': ('collection.tctaste', encode_profile(shared))}).status_code == 200
            guest = app.state.ctx.guest_profile
            assert guest.document == shared
            queue = guest.radio_entries()
            assert queue and guest.ranked()
            for invalid in malformed:
                response = http.post('/share/open', files={
                    'file': ('invalid.tctaste', encode_profile(invalid))})
                assert response.status_code == 200
                assert 'The taste share has invalid' in response.text
                assert app.state.ctx.guest_profile is guest
                assert guest.document == shared
                assert guest.radio_entries() == queue
            assert http.get('/share').status_code == 200
            for source in ('mix', 'on_air'):
                assert http.post('/share/play', data={'source': source}).json() == {'status': 'playing'}
                assert player.entries and all(entry['videoId'] for entry in player.entries)
            print({'catalog': len(shared['catalog']), 'rejected_imports': len(malformed),
                   'radio_queue': len(queue), 'guest_preserved': app.state.ctx.guest_profile is guest})
