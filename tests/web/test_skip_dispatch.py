"""A YouTube Skip dispatches independently of worker and browser completion."""
from threading import Event

import pytest
from fastapi.testclient import TestClient

from yt_playlist.web.app import create_app


@pytest.mark.parametrize('connected', [False, True])
def test_skip_dispatch_never_enters_worker_or_creates_browser_reply(store, monkeypatch, connected):
    app = create_app(store, lambda: {}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        ctx = app.state.ctx
        entered, release = Event(), Event()
        frames = []
        ctx.bridge._send = (lambda _: None) if connected else None
        ctx.bridge.account_bound_next = True
        actual = dict(video_id='repeat', playlist_ytm_id='PL', queue_item={'index': 3},
                      brand_known=True, brand_id='main', playback_id='document', paused=False)
        ctx.bridge.now_playing = dict(actual)

        def send(frame):
            frames.append(frame)
            return True

        async def no_handshake(*args, **kwargs):
            pytest.fail('Skip must not await an extension acknowledgement')

        monkeypatch.setattr(ctx.bridge, 'send_control', send)
        monkeypatch.setattr(ctx.bridge, 'request_control', no_handshake)
        assert not hasattr(ctx.radio, 'skip'), 'Radio must not retain a second Skip implementation'

        def busy_writer():
            entered.set()
            assert release.wait(5)

        future = ctx.work.submit(busy_writer)
        try:
            assert entered.wait(2)
            result = client.post('/now-playing/next', json={'videoId': 'repeat'}).json()
            assert result == {'ok': connected}
            assert not future.done(), 'The worker must still be held when HTTP completes'
            assert ctx.bridge.now_playing == actual, 'Dispatch does not invent a song change'
            assert ctx.bridge._pending == {}
            assert frames == ([{'type': 'next', 'videoId': 'repeat', 'brandId': 'main',
                               'playlist': 'PL', 'queueIndex': 3}] if connected else [])
            # A different videoId still dispatches one-way without context guards;
            # an empty videoId is rejected.
            assert client.post('/now-playing/next', json={'videoId': 'stale'}).json() == {'ok': connected}
            assert frames == ([
                {'type': 'next', 'videoId': 'repeat', 'brandId': 'main', 'playlist': 'PL', 'queueIndex': 3},
                {'type': 'next', 'videoId': 'stale'},
            ] if connected else [])
            assert client.post('/now-playing/next', json={'videoId': ''}).json() == {
                'ok': False, 'error': 'displayed video ID is required'}
        finally:
            release.set()
            future.result(5)
