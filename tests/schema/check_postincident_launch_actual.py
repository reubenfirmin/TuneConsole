"""Replay current On Air and Mix Tape launch routes on a private installed library."""

import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient, _track
from tests.library_image.fixtures import managed_database
from tests.schema.check_mix_launch_actual import OfferedMixes
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('background_work', [
    pytest.param(False, id='quiet'),
    pytest.param(True, id='background'),
])
def test_postincident_library_can_start_on_air_and_a_rendered_mix(monkeypatch, background_work):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, dict, background_work=background_work)
        with TestClient(app, base_url='http://localhost') as client:
            offer = app.state.ctx.radio.seeds()
            assert offer['tracks'], 'No current On Air starter songs'
            seed = next((row for row in offer['tracks'] if row.get('video_id')), offer['tracks'][0])
            started = client.post('/radio/start', json={
                'recording_key': seed['key'], 'menu_id': offer['menu_id'],
                'launch_id': 'review-postincident-on-air',
            })
            print(f'on-air source={seed.get("video_id") and "youtube" or "local"} '
                  f'status={started.status_code} body={started.text[:1000]}', flush=True)
            assert started.status_code == 200 and started.json().get('ok') is True

            response = client.get('/', params={'panel': 'directions'})
            assert response.status_code == 200, response.text[:1000]
            cards = [card for card in OfferedMixes(response.text).cards if card['tracks']]
            assert cards, 'Current library rendered no playable Mix Tape cards'
            selected = cards[0]
            account = store.accounts.get_master_account()
            provider = FakeClient(catalog={
                row['video_id']: _track(row['video_id'], row['title'], row['artist'])
                for row in selected['tracks'] if row.get('video_id')
            })
            app.state.ctx.client_provider = lambda: {account.id: provider}
            generated = client.post('/home/generate', headers={'HX-Request': 'true'}, data={
                'name': selected['name'], 'recipe': selected['recipe'],
                'tracks': json.dumps(selected['tracks']), 'mix_card': '1',
                'launch_id': 'review-postincident-mix',
            })
            print(f'mix tracks={len(selected["tracks"])} status={generated.status_code} '
                  f'body={generated.text[:1000]}', flush=True)
            assert generated.status_code == 200
            assert ('data-generated-playlist' in generated.text
                    or generated.headers.get('X-Mix-Playback') == '1')
