"""Independent frontend mutations during an original pending YouTube request."""
import json
from threading import Event, Thread

import pytest
from fastapi.testclient import TestClient

from tests.core.test_bridge import loop
from tests.test_playlist_mirroring import MirrorClient, _playlist, _video
from yt_playlist.core.bridge import Bridge
from yt_playlist.integrations.youtube_music import YouTubeMusicIAO
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('operation', ['read', 'mutation', 'control'])
def test_frontend_save_finishes_before_original_youtube_reply(
        file_backed_store, loop, operation, record_property):
    store = file_backed_store
    store.accounts.upsert_account('main', None, True)
    app = create_app(store, dict, background_work=False)
    ctx = app.state.ctx
    client = TestClient(app, base_url='http://localhost')
    bridge, frames = Bridge(), []
    sent, finished = Event(), Event()
    responses, failures = [], []

    async def send(frame):
        frames.append(frame)
        sent.set()

    bridge.connect(send, loop)
    access = YouTubeMusicIAO(bridge, min_interval=0)

    def background():
        if operation == 'control':
            return bridge.request_control_sync({'type': 'radio-session'})
        endpoint = 'browse' if operation == 'read' else 'browse/edit_playlist'
        return access.request('POST', 'https://music.youtube.com/youtubei/v1/' + endpoint, {}).json()

    waiting = ctx.work.coordinator.submit(background)
    request = None
    try:
        assert sent.wait(5), 'The original provider operation did not dispatch'

        def save():
            try:
                responses.append(client.post('/settings/discogs-token',
                    data={'key': 'review-controlled-placeholder'}))
            except BaseException as exc:
                failures.append(exc)
            finally:
                finished.set()

        request = Thread(target=save)
        request.start()
        assert finished.wait(5), 'The ordinary frontend save waited for the provider reply'
        assert not failures, failures
        response, = responses
        assert response.status_code == 204, response.text
        assert store.settings.get_setting('discogs_token') == 'review-controlled-placeholder'
        assert not waiting.done(), 'The worker finished before the reply was released'
        assert len(frames) == 1
        original_id = frames[0]['id']
        bridge.resolve(original_id, 200, '{"original_reply":true}')
        expected = (200, '{"original_reply":true}') if operation == 'control' else {'original_reply': True}
        assert waiting.result(5) == expected
        assert len(frames) == 1 and frames[0]['id'] == original_id
        assert not bridge._pending
        record_property('observed', json.dumps({
            'operation': operation, 'entry': 'POST /settings/discogs-token',
            'http_status': response.status_code, 'saved_before_reply': True,
            'dispatch_count': len(frames), 'same_response_consumed': True}))
    finally:
        bridge.disconnect()
        if request is not None:
            request.join(5)
            assert not request.is_alive()
        client.close()
        ctx.work.coordinator.shutdown()
        assert ctx.work.coordinator.join(5)
        ctx.rec_worker.preparation.close()


@pytest.mark.parametrize('during', ['read', 'append'])
def test_http_removal_survives_a_mirror_reply_for_the_older_contents(
        file_backed_store, loop, during, record_property):
    store = file_backed_store
    bridge, frames = Bridge(), []
    sent, finished = Event(), Event()
    responses, failures = [], []

    async def send(frame):
        frames.append(frame)
        sent.set()

    bridge.connect(send, loop)
    access = YouTubeMusicIAO(bridge, min_interval=0)

    class DelayedMirror(MirrorClient):
        delay = None

        def wait(self, operation):
            if self.delay == operation:
                self.delay = None
                endpoint = 'browse' if operation == 'read' else 'browse/edit_playlist'
                access.request('POST', 'https://music.youtube.com/youtubei/v1/' + endpoint, {})

        def get_playlist(self, *args, **kwargs):
            detail = super().get_playlist(*args, **kwargs)
            self.wait('read')
            return detail

        def add_playlist_items(self, *args, **kwargs):
            receipt = super().add_playlist_items(*args, **kwargs)
            self.wait('append')
            return receipt

    provider = DelayedMirror()
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'one')
    providers = {account: provider}
    assert store.playlists.reconcile_mirror(playlist, providers) == 'confirmed'
    saved = store.playlists.device_playlist(playlist)
    store.playlists.edit_device_playlist(playlist, saved['content_hash'], 'append',
                                         added=[_video(store, 'two')])
    occurrence = store.playlists.device_playlist(playlist)['entries'][-1]['id']
    app = create_app(store, lambda: providers, background_work=False)
    ctx = app.state.ctx
    client = TestClient(app, base_url='http://localhost')
    provider.delay = during
    waiting = ctx.work.coordinator.submit(lambda: store.playlists.reconcile_mirror(playlist, providers))
    request = None
    try:
        assert sent.wait(5), 'Mirror repair did not reach its provider wait'

        def remove():
            try:
                responses.append(client.post(f'/playlist/{playlist}/remove-track',
                    data={'occurrence_id': str(occurrence)}))
            except BaseException as exc:
                failures.append(exc)
            finally:
                finished.set()

        request = Thread(target=remove)
        request.start()
        assert finished.wait(5), 'The playlist removal waited for the older provider response'
        assert not failures, failures
        response, = responses
        assert response.status_code == 200, response.text
        assert [row['primary_video_id'] for row in store.playlists.device_playlist(playlist)['entries']] == ['one']
        assert not waiting.done() and len(frames) == 1
        bridge.resolve(frames[0]['id'], 200, '{}')
        assert waiting.result(5) in {'changed', 'pending_update'}
        state = store.playlists.mirror_state(playlist)
        if during == 'append':
            assert json.loads(state['mirror_attempt'])['appended']['two'] == 1
        remote = state['provider_playlist_id']
        first_repair = ctx.work.coordinator.submit(
            lambda: store.playlists.reconcile_mirror(playlist, providers)).result(5)
        if during == 'append':
            assert first_repair == 'advanced'
            first_repair = ctx.work.coordinator.submit(
                lambda: store.playlists.reconcile_mirror(playlist, providers)).result(5)
        assert first_repair == 'confirmed'
        assert [row['videoId'] for row in provider.playlists[remote]['tracks']] == ['one']
        assert len(frames) == 1
        record_property('observed', json.dumps({
            'during': during, 'entry': 'POST /playlist/{pid}/remove-track',
            'removed_before_reply': True, 'final_remote_order': ['one'],
            'original_response_dispatches': len(frames)}))
    finally:
        bridge.disconnect()
        if request is not None:
            request.join(5)
            assert not request.is_alive()
        client.close()
        ctx.work.coordinator.shutdown()
        assert ctx.work.coordinator.join(5)
        ctx.rec_worker.preparation.close()
