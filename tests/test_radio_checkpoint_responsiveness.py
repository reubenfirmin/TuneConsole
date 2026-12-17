"""A dirty checkpoint cannot block live views or overtake a newer queue owner."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.radio_session_support import (
    uncontended_poc as poc, completed_radio_schema, completed_radio_store, play,
    wait_for_preparation,
)
from yt_playlist.web.routes import radio_session
from yt_playlist.web.routes.bridge import build as bridge_routes


def _status_app(controller):
    app = FastAPI()
    app.include_router(radio_session.build(controller.ctx))
    app.include_router(bridge_routes(controller.ctx))
    return app


def test_checkpoint_waiting_for_writer_leaves_live_status_available(poc, monkeypatch):
    controller, remote, frames, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    session = controller.session
    session.candidates.now_sampled_at += 1  # Force a real dirty checkpoint.
    entered = threading.Event()
    save = controller.persistence.save

    def saving(current, *, store=None, now=None):
        entered.set()
        return save(current, store=store, now=now)

    monkeypatch.setattr(controller.persistence, 'save', saving)
    before = deepcopy((remote.playlists, remote.creations, remote.writes, frames))
    checkpoint, polls = None, []
    with TestClient(_status_app(controller)) as client, ThreadPoolExecutor(max_workers=3) as workers:
        try:
            # This is the actual writer admission lock. Replacing save with a
            # fake success would hide the lock ordering this test must prove.
            with controller.ctx.store._lock:
                checkpoint = workers.submit(controller._persist, session)
                assert entered.wait(3), 'Checkpoint save was not attempted'
                polls = [workers.submit(client.get, path) for path in ('/radio/status', '/bridge/status')]
                radio, bridge = [poll.result(timeout=2) for poll in polls]
                assert radio.status_code == bridge.status_code == 200
                assert radio.json()['active']
                assert radio.json()['playlist_id'] == session.local_id
                assert bridge.json()['radio']
                assert not checkpoint.done()
        finally:
            if checkpoint is not None:
                checkpoint.result(timeout=5)
            for poll in polls:
                poll.result(timeout=5)
    assert controller.persistence.load()['candidate_context']['now_sampled_at'] == session.candidates.now_sampled_at
    assert (remote.playlists, remote.creations, remote.writes, frames) == before


@pytest.mark.parametrize('newer', ['stop', 'rotation', 'session'])
def test_waiting_checkpoint_cannot_replace_a_later_saved_owner(poc, monkeypatch, newer):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    original = controller.session
    original.candidates.now_sampled_at += 1
    entered, release = threading.Event(), threading.Event()
    owner = [None]
    save = controller.persistence.save

    def held(current, *, store=None, now=None):
        if threading.get_ident() == owner[0]:
            entered.set()
            assert release.wait(5), 'The test did not release the older save'
        return save(current, store=store, now=now)

    def older_save():
        owner[0] = threading.get_ident()
        controller._persist(original)

    def supersede():
        if newer == 'stop':
            assert controller.stop()['ok']
        elif newer == 'rotation':
            occurrence = controller.recordings.entries(original)[2]['occurrenceId']
            assert controller.rotate_recording(original.episode_id, occurrence)['changed']
        else:
            assert controller.start(seed_video_id='v20')['ok']
        wait_for_preparation(controller)
        return controller.ctx.store.radio_checkpoints.load()

    monkeypatch.setattr(controller.persistence, 'save', held)
    with ThreadPoolExecutor(max_workers=2) as workers:
        older = workers.submit(older_save)
        later = None
        try:
            assert entered.wait(2), 'Older checkpoint did not reach the save boundary'
            later = workers.submit(supersede)
            expected = later.result(timeout=3)
            assert not older.done()
        finally:
            release.set()
            older.result(timeout=5)
            if later is not None:
                later.result(timeout=5)
    assert controller.ctx.store.radio_checkpoints.load() == expected
    state = controller.persistence.load()
    if newer == 'stop':
        assert state['stopped'] and original.stop.is_set()
    elif newer == 'rotation':
        assert state['position'] == state['furthest'] == 2
        assert len(state['tracks']) == 5
    else:
        assert state['episode_id'] != original.episode_id
        assert state['episode_id'] == controller.session.episode_id


def test_stop_while_checkpoint_waits_for_writer_keeps_live_status_available(poc, monkeypatch):
    controller, remote, frames, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    session = controller.session
    session.candidates.now_sampled_at += 1
    saving, stopped = threading.Event(), threading.Event()
    save, request_stop = controller.persistence.save, session.request_stop

    def waiting(current, *, store=None, now=None):
        # Signal before writer admission. Signalling from _write would wait for
        # the very writer held below and could never exercise live cancellation.
        saving.set()
        return save(current, store=store, now=now)

    def stop_requested(*, reason='requested'):
        request_stop(reason=reason)
        stopped.set()

    monkeypatch.setattr(controller.persistence, 'save', waiting)
    monkeypatch.setattr(session, 'request_stop', stop_requested)
    before = deepcopy((remote.playlists, remote.creations, remote.writes, frames))
    checkpoint, stopping, polls = None, None, []
    with TestClient(_status_app(controller)) as client, ThreadPoolExecutor(max_workers=4) as workers:
        try:
            with controller.ctx.store._lock:
                checkpoint = workers.submit(controller._persist, session)
                assert saving.wait(2), 'Dirty checkpoint did not reach writer admission'
                stopping = workers.submit(controller.stop)
                assert stopped.wait(2), 'Stop could not update live state while the writer was held'
                polls = [workers.submit(client.get, path) for path in ('/radio/status', '/bridge/status')]
                radio, bridge = [poll.result(timeout=2) for poll in polls]
                assert radio.status_code == bridge.status_code == 200
                assert not radio.json()['active'] and radio.json()['stopped']
                assert not bridge.json()['radio']
                assert not checkpoint.done()
                assert stopping.result(timeout=2)['ok']
        finally:
            # Release the real writer before joining, including when an
            # assertion fails; no failed check may strand a worker in teardown.
            for future in [checkpoint, stopping, *polls]:
                if future is not None:
                    future.result(timeout=5)
    controller.work.command(lambda: None)
    saved = controller.persistence.load()
    assert saved['stopped'] and saved['candidate_context']['now_sampled_at'] == session.candidates.now_sampled_at
    # Stop releases the extension without mutating the provider playlist.
    assert (remote.playlists, remote.creations, remote.writes) == before[:3]
    assert frames == [*before[3], {'type': 'radio-session', 'stop': True}]
