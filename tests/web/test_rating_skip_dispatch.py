"""Saved advancing ratings never wait for extension completion or replay Next."""
import asyncio
from threading import Event
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.test_rating_capture import eventually
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('endpoint', ['now-playing', 'recording'])
@pytest.mark.parametrize('delivery', ['withheld', 'ignored', 'disconnected'])
def test_advancing_dislike_releases_http_and_writer_without_native_completion(
        file_backed_store, monkeypatch, endpoint, delivery):
    store = file_backed_store
    account = store.accounts.upsert_account('Listener', 'brand', True)
    store.accounts.upsert_account('Other listener', 'other', False)
    store.tracks.upsert_track('rated-song', 'Rated song', 'Artist', duration_s=180)
    store.tracks.upsert_track('other-song', 'Other song', 'Artist', duration_s=180)
    recording = store.tracks.recording_for_source('rated-song')
    other = store.tracks.recording_for_source('other-song')
    provider, frames, entered = FakeClient(), [], Event()
    app = create_app(store, lambda: {account: provider}, background_work=False)
    held = None

    async def send(frame):
        frames.append(frame)
        entered.set()
        if delivery == 'withheld':
            await held.wait()

    forbidden = Mock(side_effect=AssertionError('Ratings cannot request extension completion'))
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        loop = client.portal.call(asyncio.get_running_loop)
        held = client.portal.call(asyncio.Event)
        connection = ctx.bridge.connect(send, loop)
        actual = dict(video_id='rated-song', brand_known=True, brand_id='brand',
                      playlist_ytm_id='PL-saved', queue_item={'index': 3},
                      playback_id='same-document', paused=False, position=20)
        ctx.bridge.observe_player(actual)
        monkeypatch.setattr(ctx.bridge, 'request_control', forbidden)
        monkeypatch.setattr(ctx.bridge, 'request_control_sync', forbidden)
        try:
            if endpoint == 'now-playing':
                response = client.post('/now-playing/rate', json={
                    'action': 'dislike', 'videoId': 'rated-song', 'likeStatus': 'DISLIKE'})
            else:
                response = client.post(f'/track/recording/{recording}/rating', data={'status': 'DISLIKE'})
            assert response.json() == {'ok': True, 'recording_id': recording, 'status': 'DISLIKE'}
            assert entered.wait(5)
            assert frames == [{'type': 'rate', 'action': 'dislike', 'videoId': 'rated-song',
                               'likeStatus': 'DISLIKE', 'brandId': 'brand', 'skip': True,
                               'playlist': 'PL-saved', 'queueIndex': 3}]
            assert provider.rated == [('rated-song', 'DISLIKE')]
            assert store.tracks.recording_rating_status(recording) == 'DISLIKE'
            assert store.tracks.item_rating(account, 'rated-song')['status'] == 'DISLIKE'
            assert store.tracks.recording_rating_status(other) == 'INDIFFERENT'
            assert ctx.bridge._pending == {} and ctx.bridge.now_playing == actual

            # Even a held transport send cannot retain the local rating capture
            # or the sole writer. The extension owns thumb/advance execution.
            later = ctx.work.submit(store.settings.set_setting, 'after-rating', 'saved')
            later.result(2)
            assert store.settings.get_setting('after-rating') == 'saved'
            eventually(lambda: not list(store.choice_capture.file.rows(kind='recording_rating')))
            if delivery == 'disconnected':
                ctx.bridge.disconnect(connection)
            client.portal.call(held.set)
            assert not ctx.bridge._pending

            # Ordinary delivery after reconnection has no unfinished native
            # completion to recover and cannot issue a second advance.
            ctx.bridge.disconnect()
            connection = ctx.bridge.connect(send, loop)
            ctx.bridge.observe_player(actual)
            ctx.work.start_worker(ctx._deliver_ratings).result(3)
            assert len(frames) == 1
            assert provider.rated == [('rated-song', 'DISLIKE')]
            assert not ctx.bridge._pending
            forbidden.assert_not_called()
        finally:
            client.portal.call(held.set)
            ctx.bridge.disconnect(connection)
