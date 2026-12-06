"""Independent mix start attribution through real extension observation capture."""
import json

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.home_fixture_support import without_metadata_providers
from tests.test_music_search import wait_for_projection
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import choice_evidence as choices
from yt_playlist.repos.history import HistoryRepo
from yt_playlist.web.app import create_app
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN


pytestmark = pytest.mark.usefixtures('without_metadata_providers')


def test_external_mix_start_and_experience_keep_their_identity_across_restart(
        file_backed_store, monkeypatch, record_property):
    store, clock = file_backed_store, [1000.]
    monkeypatch.setattr(updatecheck, 'is_dev_install', lambda: True)
    account = store.accounts.upsert_account('Main', None, True)
    video = 'a1234567890'
    source = store.tracks.upsert_track(video, 'Shared song', 'Review artist', available=True)
    playlists = {}
    for external in ('PL-generated-review', 'PL-other-review'):
        pid = store.playlists.upsert_playlist(account, external, external, 1, 'review', 900.)
        store.playlists.set_playlist_tracks(pid, [source])
        playlists[external] = pid
    opportunity = choices.issue(store, 'mixes', [
        {'id': 'comfort', 'intent': 'comfort', 'genres': ['jazz'], 'tracks': []}],
        900., context={}, opportunity_id='external-mix-review')
    store.playlist_recipes.set_recipe('PL-generated-review',
        {'opportunity_id': opportunity, 'option_id': 'comfort'}, now=901.)

    def frame(external, *, kind='play', position=20., new_queue=False):
        return {'type': kind, 'videoId': video, 'title': 'Shared song',
                'artist': 'Review artist', 'playlist': external,
                'brandKnown': True, 'brandId': '', 'videoVerified': True,
                'metadataVerified': True, 'outputReady': True, 'paused': False,
                'playbackId': 'a' * 32, 'listeningId': 'review-' + external,
                'position': position, 'newQueueStart': new_queue,
                'queueItem': {'videoId': video, 'playlist': external, 'index': 0}}

    def responses(target):
        return [row for row in target.rec_ledger.evidence().records('response')
                if row['opportunity_id'] == opportunity]

    def snapshot(target):
        return sorted((row['kind'], row['id']) for row in responses(target))

    def live(target):
        return HistoryRepo(target).listening_window_plays(900., clock[0], live_only=True)

    app = create_app(store, lambda: {account: FakeClient()},
                     now_fn=lambda: clock[0], background_work=False)
    with TestClient(app, base_url='http://localhost') as http:
        with http.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
            ws.send_json(frame('PL-other-review', new_queue=True))
            wait_for_projection(lambda: (app.state.ctx.bridge.now_playing or {}).get('video_id'), video)
            wait_for_projection(lambda: [row['playlist_ytm_id'] for row in live(store)],
                                ['PL-other-review'])
            assert app.state.ctx.work.wait(5)
            assert not responses(store)
            record_property('unrelated_playlist_live_history', json.dumps(live(store)))
            clock[0] += 1
            ws.send_json(frame('PL-generated-review', new_queue=True))
            wait_for_projection(lambda: sorted(row['kind'] for row in responses(store)),
                                ['experience', 'start'])
            assert [row['playlist_ytm_id'] for row in live(store)] == [
                'PL-other-review', 'PL-generated-review']
            original = snapshot(store)
            for position, kind in enumerate(('play', 'now-heartbeat', 'play'), 21):
                clock[0] += 1
                ws.send_json(frame('PL-generated-review', kind=kind, position=position))
            wait_for_projection(lambda: (app.state.ctx.bridge.now_playing or {}).get('position'), 23)
            assert app.state.ctx.work.wait(5)
            assert snapshot(store) == original
            assert all(row['option_id'] == 'comfort' for row in responses(store))
            assert all(row['details']['playlist_id'] == playlists['PL-generated-review']
                       for row in responses(store))
            assert all(row['details']['playlist'] == 'PL-generated-review'
                       for row in responses(store))
            record_property('initial_responses', json.dumps(responses(store)))

    reopened = Store.open_current(store._db_path)
    try:
        clock[0] += 1
        restarted = create_app(reopened, lambda: {account: FakeClient()},
                               now_fn=lambda: clock[0], background_work=False)
        with TestClient(restarted, base_url='http://localhost') as http:
            assert snapshot(reopened) == original
            with http.websocket_connect('/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
                ws.send_json(frame('PL-generated-review'))
                wait_for_projection(lambda: (restarted.state.ctx.bridge.now_playing or {}).get('video_id'), video)
                assert restarted.state.ctx.work.wait(5)
                assert snapshot(reopened) == original
                assert len(live(reopened)) == 2
                record_property('after_restart', json.dumps(responses(reopened)))
                record_property('history_after_restart', json.dumps(live(reopened)))
                record_property('entry', '/bridge/ws real capture and coordinator projection')
                record_property('controlled', 'prepared offer, recipe, provider playlists, extension frames and clock')
    finally:
        reopened.conn.close()
