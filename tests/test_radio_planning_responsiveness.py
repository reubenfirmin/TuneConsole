"""Detached stream planning cannot own the foreground queue or live state."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from threading import Event

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from tests.radio_session_support import poc, wait_for_preparation
from yt_playlist.web.routes.bridge import build as bridge_routes


@pytest.mark.parametrize('stop', [False, True])
def test_ongoing_planning_keeps_bridge_status_and_readers_available(poc, monkeypatch, stop):
    radio, _, _, _, songs = poc
    assert radio.start(songs[0]['video_id'])['ok']
    wait_for_preparation(radio)
    session = radio.session
    entered, release = Event(), Event()
    prepare = radio.listening.prepare_direction
    original = deepcopy(session.directions.slots[3])

    def held(*args, **kwargs):
        result = prepare(*args, **kwargs)
        entered.set()
        assert release.wait(10), 'Alternative planning was not released'
        return result

    monkeypatch.setattr(radio.listening, 'prepare_direction', held)
    app = FastAPI()
    radio.ctx.bridge.resumable_player = None
    app.include_router(bridge_routes(radio.ctx))
    with TestClient(app) as client, ThreadPoolExecutor(4) as callers:
        radio.queue.directions.request(session, force=True, slots=[3])
        try:
            assert entered.wait(5)
            polls = [callers.submit(client.get, '/bridge/status') for _ in range(3)]
            for poll in polls:
                response = poll.result(2)
                assert response.status_code == 200 and response.json()['radio']
            assert radio.work.submit(lambda: 'next action').result(2) == 'next action'
            with radio.ctx.store.read_view() as reader:
                assert reader.accounts.get_master_account() is not None
            assert session.directions.slots[3] == original
            if stop:
                assert callers.submit(radio.stop).result(2)['ok']
        finally:
            release.set()
    wait_for_preparation(radio)
    assert session.stopped_by_user is stop
    assert (session.directions.slots[3] == original) is stop
    assert radio.ctx.bridge.now_playing is None


def test_late_alternative_cannot_replace_the_stream_the_listener_selected(poc, monkeypatch):
    radio, _, _, _, songs = poc
    assert radio.start(songs[0]['video_id'])['ok']
    wait_for_preparation(radio)
    session = radio.session
    selected = session.directions.slots[3]['id']
    entered, release = Event(), Event()
    prepare = radio.listening.prepare_direction
    held_once = False

    def held(s, slot, **kwargs):
        nonlocal held_once
        result = prepare(s, slot, **kwargs)
        if slot == 3 and not held_once:
            held_once = True
            entered.set()
            assert release.wait(10)
        return result

    monkeypatch.setattr(radio.listening, 'prepare_direction', held)
    radio.queue.directions.request(session, force=True, slots=[3])
    try:
        assert entered.wait(5)
        state = radio.status()
        with ThreadPoolExecutor(1) as callers:
            choice = callers.submit(radio.select, selected, state['menu_id']).result(2)
        assert choice['ok'] and session.directions.active == 3
    finally:
        release.set()
    wait_for_preparation(radio)
    assert session.directions.active == 3 and session.directions.slots[3]['id'] == selected
    assert radio.ctx.bridge.now_playing is None


@pytest.mark.parametrize('change', ['selection', 'failure'])
def test_detached_tuning_keeps_current_state_when_superseded_or_failed(poc, monkeypatch, change):
    radio, _, _, _, songs = poc
    assert radio.start(songs[0]['video_id'])['ok']
    wait_for_preparation(radio)
    session = radio.session
    candidates = session.candidates
    source = candidates.planning_model()
    original_tuning = dict(candidates.tuning)
    entered, release = Event(), Event()
    for_tuning = source.for_tuning if hasattr(source, 'for_tuning') else None

    # RestoredCandidates always exposes the installed tuning boundary, even
    # when the deterministic fixture's underlying picker has no fork method.
    owner = source if for_tuning is not None else candidates
    for_tuning = owner.for_tuning

    def held(values):
        entered.set()
        assert release.wait(10), 'Tuning input loading was not released'
        if change == 'failure':
            raise RuntimeError('Temporary tuning input failure')
        return for_tuning(values)

    monkeypatch.setattr(owner, 'for_tuning', held)
    with ThreadPoolExecutor(1) as callers:
        tuning = callers.submit(radio.tune, {'comfort': .1, 'theme': .9, 'energy': .2})
        try:
            assert entered.wait(5)
            assert radio.status()['active'] and session.candidates is candidates
            assert radio.work.submit(lambda: 'next action').result(2) == 'next action'
            if change == 'selection':
                state = radio.status()
                branch = state['directions'][2]
                selected = branch['id']
                assert radio.select(selected, state['menu_id'])['ok']
        finally:
            release.set()
        if change == 'failure':
            with pytest.raises(RuntimeError, match='Temporary tuning input failure'):
                tuning.result(10)
        else:
            assert not tuning.result(10)['ok']
    wait_for_preparation(radio)
    assert session.candidates is candidates and candidates.tuning == original_tuning
    if change == 'selection':
        assert session.directions.slots[session.directions.active]['id'] == selected


def test_live_radio_projection_needs_no_reader_slot(poc):
    radio, _, _, _, songs = poc
    assert radio.start(songs[0]['video_id'])['ok']
    wait_for_preparation(radio)
    with ExitStack() as stack:
        for _ in range(4):
            stack.enter_context(radio.ctx.store.read_view())
        assert radio.state()['local_id'] == radio.session.local_id
