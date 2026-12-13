"""Active stream refills are independent cancellable application jobs."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event

from tests.radio_session_support import poc, wait_for_preparation


def test_stop_and_status_remain_available_during_active_stream_refill(poc, monkeypatch):
    radio, _, frames, _, songs = poc
    assert radio.start(songs[0]['video_id'])['ok']
    wait_for_preparation(radio)
    session = radio.session
    entered, release = Event(), Event()
    prepare = radio.listening.prepare_direction
    original = deepcopy(session.directions.slots[session.directions.active])

    def held(*args, **kwargs):
        result = prepare(*args, **kwargs)
        entered.set()
        assert release.wait(10), 'Active refill was not released'
        return result

    monkeypatch.setattr(radio.listening, 'prepare_direction', held)
    radio.queue.directions.request(session, slots=[session.directions.active])
    try:
        assert entered.wait(5)
        with ThreadPoolExecutor(2) as callers:
            assert callers.submit(radio.status).result(2)['active']
            assert radio.work.submit(lambda: 'next action').result(2) == 'next action'
            assert callers.submit(radio.stop).result(2)['ok']
        radio.work.command(lambda: None)
        assert radio.persistence.load()['stopped']
        saved = radio.ctx.store.playlists.device_playlist(session.local_id)
        dispatched = list(frames)
    finally:
        release.set()
    wait_for_preparation(radio)
    assert session.stop.is_set() and session.stopped_by_user
    assert session.directions.slots[session.directions.active] == original
    assert radio.ctx.store.playlists.device_playlist(session.local_id) == saved
    assert frames == dispatched and radio.ctx.bridge.now_playing is None


def test_active_refill_retries_a_temporary_failure_without_clearing_the_offer(poc, monkeypatch):
    radio, _, _, _, songs = poc
    assert radio.start(songs[0]['video_id'])['ok']
    wait_for_preparation(radio)
    session = radio.session
    active = session.directions.active
    original = deepcopy(session.directions.slots[active])
    entered, release = Event(), Event()
    prepare = radio.listening.prepare_direction
    calls = []

    def unavailable(s, slot, **kwargs):
        calls.append(slot)
        if len(calls) == 1:
            entered.set()
            assert release.wait(10)
            raise OSError('Temporary catalog read failure')
        return prepare(s, slot, **kwargs)

    monkeypatch.setattr(radio.listening, 'prepare_direction', unavailable)
    radio.queue.directions.request(session, slots=[active])
    try:
        assert entered.wait(5)
        assert session.directions.slots[active] == original
        assert radio.status()['active']
        assert radio.work.submit(lambda: 'next action').result(2) == 'next action'
    finally:
        release.set()
    wait_for_preparation(radio)
    assert calls == [active, active]
    assert session.directions.slots[active]['id'] == original['id']
    assert len(session.directions.slots[active]['tracks']) == 6
    assert not session.directions.pending and not session.directions_worker_active
    assert radio.ctx.bridge.now_playing is None
