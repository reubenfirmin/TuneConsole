"""Stop interrupts preparation through the ordinary application's HTTP routes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from threading import Event, current_thread

import pytest
from fastapi.testclient import TestClient

from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient, _playlist
from yt_playlist.web.app import create_app
from yt_playlist.core.worker_coordinator import URGENT


@pytest.fixture
def radio_app(store, monkeypatch):
    returning_listener(store, 'radio')
    account = store.accounts.upsert_account('main', None, True)
    playlists = [
        _playlist(store, account, *(f'stop-{episode}-{i}' for i in range(4)))
        for episode in range(2)
    ]
    provider = MirrorClient()
    app = create_app(store, lambda: {account: provider}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        monkeypatch.setattr(radio.policy, 'next_track', lambda _: None)
        yield client, radio, playlists


def start(client, radio, playlist, launch_id):
    response = client.post('/radio/start', json={'playlist_id': playlist, 'launch_id': launch_id})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['ok'], result
    assert radio.work.wait(10)
    return result


@contextmanager
def held_preparation(radio):
    entered, release = Event(), Event()

    def prepare():
        entered.set()
        assert release.wait(15), 'Test did not release preparation'

    # Ordinary calculations run on independent readers. Hold the actual FIFO
    # writer to establish that Stop does not wait for checkpoint publication.
    pending = radio.work.coordinator.submit(prepare, priority=URGENT)
    try:
        assert entered.wait(5)
        yield pending
    finally:
        release.set()
        pending.result(5)


@pytest.mark.parametrize('target', ['episode_id', 'launch_id', None])
def test_http_stop_interrupts_preparation_and_queues_only_its_checkpoint(
        radio_app, store, monkeypatch, target):
    client, radio, playlists = radio_app
    started = start(client, radio, playlists[0], 'current-launch')
    saved_on = []
    save = radio.persistence.save

    def record_save(*args, **kwargs):
        saved_on.append(current_thread().name)
        return save(*args, **kwargs)

    body = {target: started[target]} if target else None
    with ThreadPoolExecutor(1) as requests:
        with held_preparation(radio) as pending:
            # Activity.wait can observe the gap between one stream's finish
            # and its next scheduled turn. A useful publication may therefore
            # commit after Start's wait but before this writer hold begins.
            # Capture the checkpoint and install save tracking only once the
            # actual writer is held, before Stop can change any live state.
            before = radio.persistence.load()
            before_directions = {
                'active': radio.session.directions.active,
                'slots': json.loads(json.dumps(radio.session.directions.slots)),
            }
            playlist = store.playlists.device_playlist(started['local_id'])
            monkeypatch.setattr(radio.persistence, 'save', record_save)
            for _ in range(2):
                response = requests.submit(client.post, '/radio/stop', json=body).result(2)
                assert response.status_code == 200 and response.json()['ok']
                assert response.json()['stopped'] and not response.json()['active']
                assert radio.session.stopped_by_user and radio.session.stop.is_set()
                assert not pending.done()
                assert radio.persistence.load() == before
                assert not saved_on
    assert radio.work.wait(10)
    checkpoint = radio.persistence.load()
    assert checkpoint['episode_id'] == started['episode_id'] and checkpoint['stopped']
    for key in ('local_id', 'tracks', 'position', 'furthest', 'transition', 'heard', 'tuning', 'choices',
                'selected_occurrence_id'):
        assert checkpoint[key] == before[key]
    for key in ('active', 'slots'):
        assert checkpoint['directions'][key] == before_directions[key]
    assert store.playlists.device_playlist(started['local_id']) == playlist
    assert saved_on and set(saved_on) == {'worker-coordinator'}


@pytest.mark.parametrize('target', ['episode_id', 'launch_id'])
def test_old_http_stop_does_not_cancel_an_admitted_replacement(radio_app, monkeypatch, target):
    client, radio, playlists = radio_app
    original = start(client, radio, playlists[0], 'old-launch')
    admitted = Event()
    launch_request = radio.launch_request

    @contextmanager
    def observe_launch(launch_id):
        with launch_request(launch_id) as launch:
            if launch_id == 'new-launch':
                admitted.set()
            yield launch

    monkeypatch.setattr(radio, 'launch_request', observe_launch)
    with ThreadPoolExecutor(2) as requests:
        with held_preparation(radio):
            replacement = requests.submit(client.post, '/radio/start', json={
                'playlist_id': playlists[1], 'launch_id': 'new-launch'})
            assert admitted.wait(5)
            stopped = requests.submit(client.post, '/radio/stop', json={
                target: original[target]}).result(2)
            assert stopped.status_code == 200 and stopped.json()['ok']
            assert radio.session.stopped_by_user and not replacement.done()
            launch, = [launch for launch in radio.launch_requests.values()
                       if launch.launch_id == 'new-launch']
            assert not launch.cancelled.is_set()
        response = replacement.result(5)
        assert response.status_code == 200 and response.json()['ok'], response.text
        current = response.json()
        assert current['episode_id'] != original['episode_id']
        for _ in range(2):
            late = client.post('/radio/stop', json={target: original[target]})
            assert late.status_code == 200 and late.json()['active']
            assert late.json()['episode_id'] == current['episode_id']
    assert radio.work.wait(10)
    checkpoint = radio.persistence.load()
    assert checkpoint['episode_id'] == current['episode_id'] and not checkpoint['stopped']
    assert radio.session.launch_id == 'new-launch' and not radio.session.stop.is_set()


def test_http_cancel_before_start_rejects_late_admission_during_preparation(radio_app):
    client, radio, playlists = radio_app
    current = start(client, radio, playlists[0], 'current-launch')
    with ThreadPoolExecutor(1) as requests:
        with held_preparation(radio) as pending:
            for _ in range(2):
                cancelled = requests.submit(client.post, '/radio/stop', json={
                    'launch_id': 'cancelled-before-start'}).result(2)
                assert cancelled.status_code == 200 and cancelled.json()['active']
                late = requests.submit(client.post, '/radio/start', json={
                    'playlist_id': playlists[1], 'launch_id': 'cancelled-before-start'}).result(2)
                assert late.status_code == 200 and not late.json()['ok']
                assert radio.session.episode_id == current['episode_id']
                assert not radio.session.stop.is_set() and not pending.done()
    assert radio.work.wait(10)
    checkpoint = radio.persistence.load()
    assert checkpoint['episode_id'] == current['episode_id'] and not checkpoint['stopped']


def test_http_checkpoint_only_cancel_is_persisted_before_the_next_restart(store, monkeypatch):
    returning_listener(store, 'radio')
    account = store.accounts.upsert_account('main', None, True)
    playlist = _playlist(store, account, 'restart-one', 'restart-two', 'restart-three')
    provider = MirrorClient()

    def application():
        app = create_app(store, lambda: {account: provider}, background_work=False)
        monkeypatch.setattr(app.state.ctx.radio.policy, 'next_track', lambda _: None)
        return app

    app = application()
    with TestClient(app, base_url='http://localhost') as client:
        started = start(client, app.state.ctx.radio, playlist, 'saved-launch')

    app = application()
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        assert radio.session is None
        before = radio.persistence.load()
        assert before['episode_id'] == started['episode_id'] and not before['stopped']
        with ThreadPoolExecutor(1) as requests:
            with held_preparation(radio) as pending:
                cancelled = requests.submit(client.post, '/radio/stop', json={
                    'launch_id': 'saved-launch'}).result(2)
                assert cancelled.status_code == 200 and cancelled.json()['ok']
                assert radio.session is None and not pending.done()
                assert radio.persistence.load() == before
        assert radio.work.wait(10)
        saved = radio.persistence.load()
        assert saved['stopped'] and saved['phase'] == 'stopped'
        assert {key: value for key, value in saved.items() if key not in {'stopped', 'phase'}} == {
            key: value for key, value in before.items() if key not in {'stopped', 'phase'}}

    app = application()
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        response = client.get('/radio/status')
        assert response.status_code == 200 and not response.json()['active']
        assert radio.work.wait(10)
        assert not client.get('/radio/status').json()['active']
        assert radio.session is None or radio.session.stopped_by_user
        assert radio.persistence.load()['stopped']
