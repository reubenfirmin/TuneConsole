"""Launch recovery follows its application job without playback observations."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient, _playlist
from yt_playlist.web import radio_recording_playback
from yt_playlist.web.app import create_app


@pytest.fixture
def radio_app(store, monkeypatch):
    returning_listener(store, 'radio')
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'first', 'second', 'third')
    app = create_app(store, lambda: {account: MirrorClient()}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        monkeypatch.setattr(radio.policy, 'next_track', lambda _: None)
        yield app, client, radio, playlist


def assert_lookup_has_no_work(client, radio, launch_id, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Launch lookup attempted application work or playback')

    with monkeypatch.context() as read:
        for owner, name in ((radio, 'prepare'), (radio, 'start'), (radio, 'join'), (radio.work, 'start_worker'),
                            (radio.ctx.bridge, 'begin_playback_intent'), (radio.ctx.bridge, 'send_control')):
            read.setattr(owner, name, forbidden)
        response = client.get(f'/radio/launch/{launch_id}')
    assert response.status_code == 200
    return response.json()


def test_lookup_distinguishes_unknown_and_cancelled_without_starting_work(radio_app, monkeypatch):
    _, client, radio, _ = radio_app
    assert assert_lookup_has_no_work(client, radio, 'missing', monkeypatch) == {
        'launch_id': 'missing', 'pending': False, 'ok': False, 'unknown': True}
    assert client.post('/radio/stop', json={'launch_id': 'cancelled'}).json()['ok']
    assert assert_lookup_has_no_work(client, radio, 'cancelled', monkeypatch) == {
        'launch_id': 'cancelled', 'pending': False, 'ok': False, 'cancelled': True}
    assert radio.session is None
    assert client.post('/radio/playing', json={'episode_id': 'unused', 'occurrence_id': 1}).status_code == 404


def test_lookup_reports_pending_then_original_result_without_playing_reports(radio_app, monkeypatch):
    _, client, radio, playlist = radio_app
    entered, release = Event(), Event()
    versioned_title = radio_recording_playback.versioned_title

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return versioned_title(*args, **kwargs)

    monkeypatch.setattr(radio_recording_playback, 'versioned_title', held)
    data = {'playlist_id': playlist, 'launch_id': 'one-job'}
    with ThreadPoolExecutor(1) as requests:
        starting = requests.submit(client.post, '/radio/start', json=data)
        try:
            assert entered.wait(5)
            assert assert_lookup_has_no_work(client, radio, 'one-job', monkeypatch) == {
                'launch_id': 'one-job', 'pending': True}
            assert radio.work.submit(lambda: 'next action').result(2) == 'next action'
        finally:
            release.set()
        started = starting.result(10).json()
    assert started['ok']
    assert radio.work.wait(10)
    result = assert_lookup_has_no_work(client, radio, 'one-job', monkeypatch)
    assert result == {'launch_id': 'one-job', 'pending': False, **started}
    assert [entry['videoId'] for entry in result['entries']] == ['first', 'second', 'third']
    assert not radio.ctx.bridge.now_playing


@pytest.mark.parametrize('live_session', [True, False])
def test_saved_launch_receipt_recovers_the_full_queue_without_restoring_a_session(
        radio_app, monkeypatch, live_session):
    _, client, radio, playlist = radio_app
    started = client.post('/radio/start', json={
        'playlist_id': playlist, 'launch_id': 'saved-launch'}).json()
    assert started['ok'] and radio.work.wait(10)
    # Successful jobs remain recoverable through the existing saved receipt
    # after bounded HTTP outcome retention expires, including after suspension.
    radio.launch_results.clear()
    with monkeypatch.context() as suspended:
        if not live_session:
            suspended.setattr(radio, 'session', None)
        result = assert_lookup_has_no_work(client, radio, 'saved-launch', monkeypatch)
        if not live_session:
            assert radio.session is None
    assert result['ok'] and result['pending'] is False
    assert result['episode_id'] == started['episode_id']
    assert [entry['videoId'] for entry in result['entries']] == ['first', 'second', 'third']
    assert not radio.ctx.bridge.now_playing


def test_lost_start_response_reconciles_original_job_without_repeating_post(radio_app, monkeypatch):
    app, _, radio, playlist = radio_app
    entered, release = Event(), Event()
    versioned_title = radio_recording_playback.versioned_title
    calls = []

    def held(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(10)
        return versioned_title(*args, **kwargs)

    monkeypatch.setattr(radio_recording_playback, 'versioned_title', held)

    async def requests():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as client:
            original = asyncio.create_task(client.post('/radio/start', json={
                'playlist_id': playlist, 'launch_id': 'lost-response'}))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                admission, = radio.launch_requests.values()
                original.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await original
                assert (await client.get('/radio/launch/lost-response')).json() == {
                    'launch_id': 'lost-response', 'pending': True}
            finally:
                release.set()
            assert await asyncio.to_thread(admission.finished.wait, 10)
            response = await client.get('/radio/launch/lost-response')
            result = response.json()
            assert response.status_code == 200 and not result['pending'] and result['ok']
            assert result['episode_id'] == radio.session.episode_id
            assert [entry['videoId'] for entry in result['entries']] == ['first', 'second', 'third']

    asyncio.run(requests())
    assert calls == [1]
    assert not radio.ctx.bridge.now_playing


def test_cancelled_pending_job_remains_cancelled_after_its_worker_drains(radio_app, monkeypatch):
    _, client, radio, playlist = radio_app
    entered, release = Event(), Event()
    versioned_title = radio_recording_playback.versioned_title

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return versioned_title(*args, **kwargs)

    monkeypatch.setattr(radio_recording_playback, 'versioned_title', held)
    with ThreadPoolExecutor(1) as requests:
        starting = requests.submit(client.post, '/radio/start', json={
            'playlist_id': playlist, 'launch_id': 'cancelled-job'})
        try:
            assert entered.wait(5)
            assert client.post('/radio/stop', json={'launch_id': 'cancelled-job'}).json()['ok']
            assert assert_lookup_has_no_work(client, radio, 'cancelled-job', monkeypatch) == {
                'launch_id': 'cancelled-job', 'pending': False, 'ok': False, 'cancelled': True}
        finally:
            release.set()
        assert not starting.result(10).json()['ok']
    assert assert_lookup_has_no_work(client, radio, 'cancelled-job', monkeypatch) == {
        'launch_id': 'cancelled-job', 'pending': False, 'ok': False, 'cancelled': True}
    assert radio.session is None


def test_failed_job_has_a_terminal_lookup_and_keeps_diagnostics_internal(radio_app, monkeypatch):
    _, client, radio, playlist = radio_app
    admitted = []

    def unavailable(*args, **kwargs):
        admitted.extend(radio.launch_requests.values())
        raise ValueError('Controlled launch preparation failure')

    monkeypatch.setattr(radio_recording_playback, 'versioned_title', unavailable)
    response = client.post('/radio/start', json={'playlist_id': playlist, 'launch_id': 'failed-job'})
    assert response.status_code == 200 and not response.json()['ok']
    result = assert_lookup_has_no_work(client, radio, 'failed-job', monkeypatch)
    assert result['launch_id'] == 'failed-job' and result['pending'] is False and result['ok'] is False
    assert not result.get('unknown') and not result.get('cancelled')
    assert 'error' not in result
    admission, = admitted
    assert admission.finished.is_set() and admission.error == 'ValueError'


def test_rotation_uses_the_app_queue_without_extension_output_and_keeps_refill_off_writer(
        radio_app, monkeypatch):
    _, client, radio, playlist = radio_app
    started = client.post('/radio/start', json={'playlist_id': playlist}).json()
    assert started['ok'] and radio.work.wait(10)
    second = started['entries'][1]['occurrenceId']
    entered, release = Event(), Event()
    requests_for_directions = []
    schedule_directions = radio._schedule_recording_directions

    def held_fill(session, position):
        assert current_thread().name.startswith('worker-reader')
        entered.set()
        assert release.wait(10)
        return False

    def requested(session):
        requests_for_directions.append(session)
        return schedule_directions(session)

    def forbidden(*args, **kwargs):
        pytest.fail('App queue rotation consulted extension output or dispatched playback')

    monkeypatch.setattr(radio, '_fill_recording_forward', held_fill)
    monkeypatch.setattr(radio, '_schedule_recording_directions', requested)
    for owner, name in ((radio, '_playing'), (radio.playback, 'observe'), (radio.playback, 'current'),
                        (radio.ctx.bridge, 'request_control_sync'), (radio.ctx.bridge, 'send_control')):
        monkeypatch.setattr(owner, name, forbidden, raising=False)
    data = {'episode_id': started['episode_id'], 'occurrence_id': second}
    with ThreadPoolExecutor(1) as requests:
        rotating = requests.submit(client.post, '/radio/rotate', json=data)
        try:
            result = rotating.result(2)
            assert result.status_code == 200 and result.json()['ok']
            assert entered.wait(5)
            assert radio.session.position == 1
            assert radio.work.submit(lambda: 'next action').result(2) == 'next action'
            scheduled = len(requests_for_directions)
            assert scheduled == 1
            repeated = requests.submit(client.post, '/radio/rotate', json=data).result(2)
            assert repeated.status_code == 200 and repeated.json()['ok']
            assert len(requests_for_directions) == scheduled
        finally:
            release.set()
    assert radio.work.wait(10)
    assert not radio.ctx.bridge.now_playing


def test_rotation_rejects_another_episode_without_scheduling_work(radio_app, monkeypatch):
    _, client, radio, playlist = radio_app
    started = client.post('/radio/start', json={'playlist_id': playlist}).json()
    assert started['ok'] and radio.work.wait(10)
    position = radio.session.position

    def forbidden(*args, **kwargs):
        pytest.fail('Unowned queue rotation attempted work')

    with monkeypatch.context() as rejected:
        rejected.setattr(radio, '_schedule_recording_directions', forbidden)
        rejected.setattr(radio, '_schedule_recording_fill', forbidden)
        result = client.post('/radio/rotate', json={
            'episode_id': 'superseded', 'occurrence_id': started['entries'][1]['occurrenceId']})
    assert result.status_code == 200 and not result.json()['ok']
    assert radio.session.position == position
