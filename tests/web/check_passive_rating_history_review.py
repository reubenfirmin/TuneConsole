"""Contrast native rating readouts with deliberate clicks through full-app capture."""
import json

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.test_rating_capture import eventually
from yt_playlist.rec import listening_analytics
from yt_playlist.web.app import create_app
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


@pytest.mark.parametrize('status', ['LIKE', 'DISLIKE'])
@pytest.mark.parametrize('entry', ['passive-play', 'explicit-click', 'native-click'])
def test_native_readout_is_not_a_new_confirmed_rating_action(
        file_backed_store, monkeypatch, record_property, status, entry):
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    video = 'a1234567890'
    store.tracks.upsert_track(video, 'Existing song', 'Artist', duration_s=180)
    recording = store.tracks.recording_for_source(video)
    now = 1792843200.
    remote = FakeClient()
    app = create_app(store, lambda: {account: remote}, now_fn=lambda: now,
                     background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        if entry == 'passive-play':
            with http.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
                ws.send_json({'type': 'play', 'videoId': video, 'title': 'Existing song',
                              'artist': 'Artist', 'likeStatus': status, 'brandId': '',
                              'brandKnown': True, 'metadataVerified': True, 'videoVerified': True,
                              'outputReady': True, 'paused': False, 'volume': 100,
                              'listeningId': 'private-native-readout', 'timeZone': 'UTC'})
                eventually(lambda: (store.tracks.item_rating(account, video) or {}).get('status') == status)
                eventually(lambda: bool(list(store.history.listening_window_plays(now - 1, now))))
            start, = store.player_events.player_events_since(now - 1, 'listen_start')
            assert json.loads(start['payload'])['rating'] == status
            assert (start['account_id'], start['video_id'], start['at']) == (account, video, now)
        elif entry == 'native-click':
            with http.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
                ws.send_json({'type': 'pevent', 'kind': 'rate', 'videoId': video,
                    'brandId': '', 'brandKnown': True, 'phase': 'settled',
                    'success': True, 'httpStatus': 200,
                    'url': 'https://music.youtube.com/youtubei/v1/like/' + (
                        'like' if status == 'LIKE' else 'dislike'),
                    'body': json.dumps({'target': {'videoId': video}})})
                eventually(lambda: (store.tracks.item_rating(account, video) or {}).get('status') == status)
        else:
            response = http.post(f'/track/recording/{recording}/rating', data={'status': status})
            assert response.status_code == 200 and response.json() == {'ok': True}
            eventually(lambda: (store.tracks.item_rating(account, video) or {}).get('status') == status)
        payload = app.state.ctx.work.start_worker(lambda: listening_analytics.build(store, now)).result(10)
        assert payload is not None
        with store.read_snapshot() as snapshot:
            actions = [row for batch in snapshot.store.listening_analytics.rating_actions(now)
                       for row in batch]
        response = http.get('/charts/listening-data')
        assert response.status_code == 200
        manifest = response.json()
        rows = []
        for chunk in manifest['chunks']:
            response = http.get('/charts/listening-chunk/' + chunk['key'])
            assert response.status_code == 200
            rows.extend(response.json()['rows'])
        columns = manifest['columns']
        totals = {name: sum(row[columns.index(name)] for row in rows)
                  for name in ('hearts', 'skulls', 'clears')}
        record_property('observed', json.dumps({'entry': entry, 'status': status,
                        'actions': actions, 'served_totals': totals}, default=str))
        expected = int(entry != 'passive-play')
        assert len(actions) == expected, f'{entry} {status} manufactured actions: {actions}'
        assert totals == {'hearts': expected if status == 'LIKE' else 0,
                          'skulls': expected if status == 'DISLIKE' else 0, 'clears': 0}
