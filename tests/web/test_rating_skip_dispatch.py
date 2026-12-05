"""Rating replies cannot retain the writer or cause a second native advance."""
import asyncio
import json
from threading import Event

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.test_rating_capture import eventually
from yt_playlist.core import fao
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('endpoint', ['now-playing', 'recording'])
@pytest.mark.parametrize('reply', ['success', 'rejected', 'disconnected'])
def test_advancing_dislike_releases_http_and_writer_before_native_reply(
        file_backed_store, monkeypatch, endpoint, reply):
    store = file_backed_store
    account = store.accounts.upsert_account('Listener', 'brand', True)
    store.accounts.upsert_account('Other listener', 'other', False)
    store.tracks.upsert_track('rated-song', 'Rated song', 'Artist', duration_s=180)
    store.tracks.upsert_track('other-song', 'Other song', 'Artist', duration_s=180)
    recording = store.tracks.recording_for_source('rated-song')
    other = store.tracks.recording_for_source('other-song')
    provider, frames, entered = FakeClient(), [], Event()
    app = create_app(store, lambda: {account: provider}, background_work=False)

    async def send(frame):
        frames.append(frame)
        if frame.get('type') == 'rate':
            entered.set()

    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        loop = client.portal.call(asyncio.get_running_loop)
        connection = ctx.bridge.connect(send, loop)
        ctx.bridge.account_bound_next = True
        actual = dict(video_id='rated-song', brand_known=True, brand_id='brand',
                      playlist_ytm_id='PL-saved', queue_item={'index': 3},
                      playback_id='same-document', paused=False, position=20)
        ctx.bridge.observe_player(actual)
        try:
            if endpoint == 'now-playing':
                response = client.post('/now-playing/rate', json={
                    'action': 'dislike', 'videoId': 'rated-song', 'likeStatus': 'DISLIKE'})
            else:
                response = client.post(f'/track/recording/{recording}/rating', data={'status': 'DISLIKE'})
            assert response.json() == {'ok': True}
            assert entered.wait(5)
            rate, = [frame for frame in frames if frame.get('type') == 'rate']
            assert rate['brandId'] == 'brand' and rate['videoId'] == 'rated-song'
            assert rate['id'] in ctx.bridge._pending
            assert provider.rated == [('rated-song', 'DISLIKE')]
            assert store.tracks.recording_rating_status(recording) == 'DISLIKE'
            assert store.tracks.item_rating(account, 'rated-song')['status'] == 'DISLIKE'
            assert store.tracks.recording_rating_status(other) == 'INDIFFERENT'

            # A normal later foreground write must complete while the native
            # thumb acknowledgement is still withheld from the reader worker.
            later = ctx.work.submit(store.settings.set_setting, 'after-rating', 'saved')
            later.result(2)
            assert store.settings.get_setting('after-rating') == 'saved'
            assert rate['id'] in ctx.bridge._pending
            record = next(store.choice_capture.file.records.glob('*-recording_rating-*.json'))
            acknowledgement_blocked = Event()
            delete = fao.delete

            def observe_delete(path, **kwargs):
                result = delete(path, **kwargs)
                if path == record and not result:
                    acknowledgement_blocked.set()
                return result

            monkeypatch.setattr(fao, 'delete', observe_delete)
            # A concurrent foreground rating read must not make an otherwise
            # successful acknowledgement disappear and replay the native Skip.
            with fao.read(record):
                if reply == 'disconnected':
                    ctx.bridge.disconnect(connection)
                else:
                    ctx.bridge.resolve(rate['id'], 200, json.dumps({'ok': reply == 'success'}))
                assert acknowledgement_blocked.wait(3)
                assert record.exists()
            eventually(lambda: not list(store.choice_capture.file.rows(kind='recording_rating')))
            next_frames = [frame for frame in frames if frame.get('type') == 'next']
            assert next_frames == ([] if reply == 'disconnected' else [{
                'type': 'next', 'videoId': 'rated-song', 'brandId': 'brand',
                'ratingAdvance': True, 'playlist': 'PL-saved', 'queueIndex': 3}])
            if reply != 'disconnected':
                assert ctx.bridge.now_playing == actual
            assert ctx.bridge._pending == {}

            # A duplicate late reply and ordinary delivery after reconnection
            # must not replay the already completed dislike or its advance.
            ctx.bridge.resolve(rate['id'], 200, json.dumps({'ok': True}))
            ctx.bridge.disconnect()
            connection = ctx.bridge.connect(send, loop)
            ctx.bridge.account_bound_next = True
            ctx.bridge.observe_player(actual)
            ctx.work.start_worker(ctx._deliver_ratings).result(3)
            assert [frame for frame in frames if frame.get('type') == 'next'] == next_frames
            assert provider.rated == [('rated-song', 'DISLIKE')]
        finally:
            ctx.bridge.disconnect(connection)
