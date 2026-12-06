"""Joined app-owned starts retain one job across retries and HTTP disconnects."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from tests.radio_session_support import radio_controller, seed_completed_pool
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, use_native_sql_calls, without_query_timing,
)
from tests.test_radio_session import settled
from yt_playlist.web.routes import radio_session


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """The route-only app has no periodic application jobs."""


@pytest.fixture(scope='module')
def radio_schema():
    with bounded_consumer_schema(()) as schema:
        yield schema


@pytest.fixture
def poc(tmp_path, radio_schema, monkeypatch):
    with _file_consumer_store(tmp_path, radio_schema) as store:
        with monkeypatch.context() as inputs:
            use_native_sql_calls(inputs)
            songs = seed_completed_pool(store)
        with radio_controller(monkeypatch, store, songs) as state:
            yield state


@pytest.mark.parametrize('from_playlist', [False, True])
@pytest.mark.parametrize('newer_play', [False, True])
def test_overlapping_retry_preserves_one_saved_launch_and_newer_play(poc, monkeypatch, from_playlist, newer_play):
    c, _, frames, _, pool = poc
    store = c.ctx.store
    store.onboarding_progress.record(1000, unlocked=['radio'])
    body = {'launch_id': 'current-launch', 'seed_playback_id': 'd' * 32}
    if from_playlist:
        account = store.accounts.get_master_account().id
        playlist = store.playlists.upsert_playlist(account, 'SOURCE', 'My mix', 3, '', 1)
        ids = store.tracks.track_ids_for_videos([track['video_id'] for track in pool[:3]])
        store.playlists.set_playlist_tracks(playlist, list(ids.values()))
        body['playlist_id'] = playlist
    else:
        store.settings.set_setting('onboard_listening_format', 'radio')
        offer = c.seeds()
        body.update(recording_key=offer['tracks'][0]['key'], menu_id=offer['menu_id'])
    entered, release, replay_admitted = Event(), Event(), Event()
    prepare, admission = c.recordings.start, c.launch_request
    begin = c.ctx.bridge.begin_playback_intent
    calls, intents = [], []
    direct = {'type': 'navigate', 'url': 'https://music.youtube.com/watch?v=newer'}

    def held_prepare(*args, **kwargs):
        result = prepare(*args, **kwargs)
        calls.append(result.local_id)
        entered.set()
        assert release.wait(10)
        return result

    def reserve():
        intent = begin()
        intents.append(intent)
        return intent

    @contextmanager
    def observe_admission(launch_id):
        with admission(launch_id) as launch:
            if launch.replay:
                replay_admitted.set()
            yield launch

    monkeypatch.setattr(c.recordings, 'start', held_prepare)
    monkeypatch.setattr(c.ctx.bridge, 'begin_playback_intent', reserve)
    monkeypatch.setattr(c, 'launch_request', observe_admission)
    app = FastAPI()
    app.include_router(radio_session.build(c.ctx))
    with TestClient(app) as client, ThreadPoolExecutor(2) as workers:
        first = workers.submit(client.post, '/radio/start', json=body)
        try:
            assert entered.wait(5)
            serial = c.tuning_serial
            second = workers.submit(client.post, '/radio/start', json=body)
            assert replay_admitted.wait(5)
            assert len(intents) == 1 and c.tuning_serial == serial
            assert client.post('/radio/stop', json={'launch_id': 'old-launch'}).json()['ok']
            current = next(iter(c.launch_requests.values()))
            assert not current.cancelled.is_set()
            if newer_play:
                assert c.ctx.bridge.send_control(direct, intent=begin())
        finally:
            release.set()
        responses = [first.result(10), second.result(10)]
    assert all(response.status_code == 200 for response in responses)
    assert len(calls) == 1
    assert store.playlists.device_playlist(calls[0]) is not None
    if newer_play:
        assert not any(response.json()['ok'] for response in responses)
        assert c.session is None and frames == [direct]
    else:
        assert all(response.json()['ok'] for response in responses)
        assert sum(bool(response.json().get('joined')) for response in responses) == 1
        settled(c)
        assert c.persistence.load()['local_id'] == calls[0]
        assert not any(frame['type'] == 'navigate' for frame in frames)


def test_joined_launch_receipt_does_not_send_or_create_again(poc):
    c, _, frames, *_ = poc
    with c.launch_request('accepted-launch') as admission:
        assert c.start(launch=admission)['ok']
    settled(c)
    before, playlist = list(frames), c.session.local_id
    with c.launch_request('accepted-launch') as replay:
        assert replay.replay and c.start(launch=replay)['joined']
    assert c.session.local_id == playlist and frames == before


def test_disconnected_start_request_retains_ownership_until_worker_finishes(poc, monkeypatch):
    c, _, frames, *_ = poc
    c.ctx.store.settings.set_setting('onboard_listening_format', 'radio')
    offer = c.seeds()
    body = {'recording_key': offer['tracks'][0]['key'], 'menu_id': offer['menu_id'],
            'seed_playback_id': 'e' * 32, 'launch_id': 'disconnected-request'}
    entered, release, replay_admitted = Event(), Event(), Event()
    prepare, admission = c.recordings.start, c.launch_request
    calls = []

    def held(*args, **kwargs):
        prepared = prepare(*args, **kwargs)
        calls.append(prepared.local_id)
        entered.set()
        assert release.wait(10)
        return prepared

    @contextmanager
    def observe_admission(launch_id):
        with admission(launch_id) as launch:
            if launch.replay:
                replay_admitted.set()
            yield launch

    monkeypatch.setattr(c.recordings, 'start', held)
    monkeypatch.setattr(c, 'launch_request', observe_admission)
    app = FastAPI()
    app.include_router(radio_session.build(c.ctx))

    async def requests():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            first = asyncio.create_task(client.post('/radio/start', json=body))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                serial = c.tuning_serial
                (owned,) = c.launch_requests.values()
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                retry = asyncio.create_task(client.post('/radio/start', json=body))
                assert await asyncio.to_thread(replay_admitted.wait, 5)
                assert c.tuning_serial == serial
                assert c.launch_requests.get(owned.cancelled) is owned
            finally:
                release.set()
            response = await asyncio.wait_for(retry, 10)
            assert response.json()['ok'] and response.json()['joined']

    asyncio.run(requests())
    settled(c)
    assert len(calls) == 1 and c.session.local_id == calls[0]
    assert not c.launch_requests
    assert not any(frame['type'] == 'navigate' for frame in frames)
