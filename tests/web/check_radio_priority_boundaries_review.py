"""Independent HTTP checks for saved playback across changed live ownership."""
from copy import deepcopy
from threading import Event, Thread

import pytest
from fastapi.testclient import TestClient

from tests.home_fixture_support import returning_listener
from tests.test_playlist_mirroring import MirrorClient, _playlist
from yt_playlist.web.app import create_app
from yt_playlist.core.worker_coordinator import URGENT


@pytest.mark.parametrize('boundary', ['stop', 'replacement'])
def test_old_http_occurrences_cannot_change_stopped_or_replaced_session(
        store, monkeypatch, boundary):
    returning_listener(store, 'radio')
    account = store.accounts.upsert_account('main', None, True)
    originals = [
        _playlist(store, account, *(f'priority-{episode}-{i}' for i in range(4)))
        for episode in range(2)
    ]
    provider = MirrorClient()
    app = create_app(store, lambda: {account: provider}, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio
        monkeypatch.setattr(radio.policy, 'next_track', lambda _: None)

        def start(playlist):
            response = client.post('/radio/start', json={'playlist_id': playlist})
            assert response.status_code == 200, response.text
            result = response.json()
            assert result['ok'], result
            first = result['entries'][0]['occurrenceId']
            rotated = client.post('/radio/rotate', json={
                'episode_id': result['episode_id'], 'occurrence_id': first})
            assert rotated.status_code == 200 and rotated.json()['ok']
            assert radio.work.wait(10)
            return result

        original = start(originals[0])
        active = start(originals[1]) if boundary == 'replacement' else original
        assert (active['episode_id'] != original['episode_id']) is (boundary == 'replacement')
        before = store.playlists.device_playlist(active['local_id'])
        first, second = active['entries'][:2]
        entered, release = Event(), Event()

        def held_preparation():
            entered.set()
            assert release.wait(15), 'Review failed to release preparation'

        # The saved checkpoint must lag only while its actual writer is held;
        # a background reader no longer blocks foreground publications.
        pending = radio.work.coordinator.submit(held_preparation, priority=URGENT)
        assert entered.wait(5)
        stop_request = None
        try:
            continuation = client.post('/radio/continue', json={
                'episode_id': active['episode_id'], 'occurrence_id': first['occurrenceId']})
            assert continuation.status_code == 200
            assert continuation.json()['entries'] == [second]
            assert radio.session.position == 0 and len(radio.session.heard) == 1
            accepted = client.post('/radio/rotate', json={
                'episode_id': active['episode_id'], 'occurrence_id': second['occurrenceId']})
            assert accepted.status_code == 200 and accepted.json()['ok']
            assert radio.session.position == 1 and len(radio.session.heard) == 2
            heard = deepcopy(radio.session.heard)
            if boundary == 'stop':
                finished, responses = Event(), []

                def stop():
                    try:
                        responses.append(client.post('/radio/stop', json={
                            'episode_id': active['episode_id']}))
                    finally:
                        finished.set()

                stop_request = Thread(target=stop)
                stop_request.start()
                assert finished.wait(2), 'HTTP Stop is still queued behind held preparation'
                stopped, = responses
                assert stopped.status_code == 200 and stopped.json()['ok']
                assert radio.session.stopped_by_user
                assert not pending.done(), 'Stop waited for preparation to finish'
            stale = {'episode_id': original['episode_id'],
                     'occurrence_id': original['entries'][0]['occurrenceId']}
            for route in ('/radio/continue', '/radio/rotate'):
                for _ in range(2):
                    rejected = client.post(route, json=stale)
                    assert rejected.status_code == 200 and not rejected.json()['ok']
                    assert not pending.done(), f'{route} waited for preparation after {boundary}'
                    assert radio.session.episode_id == active['episode_id']
                    assert radio.session.position == 1 and radio.session.heard == heard
            assert not release.is_set() and not pending.done()
            assert radio.persistence.load()['position'] == 0
            assert store.playlists.device_playlist(active['local_id']) == before
        finally:
            release.set()
            pending.result(5)
            if stop_request is not None:
                stop_request.join(5)
                assert not stop_request.is_alive()
        radio.work.command(lambda: None)
        checkpoint = radio.persistence.load()
        assert checkpoint['episode_id'] == active['episode_id']
        assert checkpoint['position'] == 1
        assert checkpoint['transition'] == 1
        assert [row['key'] for row in checkpoint['heard']] == [
            first['recordingKey'], second['recordingKey']]
        assert bool(checkpoint['stopped']) is (boundary == 'stop')
        assert store.playlists.device_playlist(active['local_id'])['entries'] == before['entries']
