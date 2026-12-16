"""Saved app queues restore independently of extension presence or receipts."""
import threading
import time

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from tests.radio_session_support import (
    uncontended_poc as poc, completed_radio_schema, completed_radio_store,
    play, wait_for_preparation,
)
from yt_playlist.composition import playback_feedback
from yt_playlist.web.radio_session import PlaylistRadio
from yt_playlist.web.routes.bridge import EXTENSION_ORIGIN, build


def _wait(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.005)
    raise AssertionError('Application work did not finish')


def test_saved_queue_restores_without_playback_and_only_app_slot_rotates_it(poc):
    original, _, frames, _, _ = poc
    assert original.start('v1')['ok']
    play(original, 'v2')
    original.work.command(original.stop_workers)
    original._persist(original.session)
    bridge = original.ctx.bridge
    bridge._send = None
    bridge.now_playing = bridge.now_playing_seen_at = None

    restored = PlaylistRadio(original.ctx)
    restored.prepare()
    wait_for_preparation(restored)
    session = restored.session
    assert restored.active and session.position == 1
    saved = restored.recordings.entries(session)
    identity = [(row['occurrenceId'], row['recordingId']) for row in saved]
    before = list(frames)

    # A fresh provider report updates presentation, not the app's playing slot.
    bridge.now_playing = {'video_id': 'v3', 'paused': False}
    bridge.now_playing_seen_at = time.monotonic()
    restored.prepare()
    wait_for_preparation(restored)
    assert session.position == 1
    assert [(row['occurrenceId'], row['recordingId'])
            for row in restored.recordings.entries(session)] == identity
    assert frames == before

    play(restored, 'v3')
    assert session.position == 2
    assert len(restored.recordings.entries(session)) >= session.position + 3
    assert not any(frame.get('type') == 'navigate' for frame in frames)


def test_repeated_prepare_rejoins_one_saved_job_and_never_revives_user_stop(poc):
    controller, _, frames, workers, _ = poc
    assert controller.start('v1')['ok']
    play(controller, 'v2')
    episode = controller.session.episode_id
    controller.work.command(controller.stop_workers)
    controller._persist(controller.session)

    restored = PlaylistRadio(controller.ctx)
    restored.prepare()
    wait_for_preparation(restored)
    assert restored.session.episode_id == episode and restored.active
    queued = len(workers)
    for _ in range(3):
        restored.prepare()
    assert len(workers) == queued

    restored.stop()
    wait_for_preparation(restored)
    stopped = PlaylistRadio(controller.ctx)
    stopped.prepare()
    wait_for_preparation(stopped)
    assert stopped.session is not None and stopped.session.stopped_by_user
    assert not stopped.active
    assert not any(frame.get('type') == 'navigate' for frame in frames)


def test_preparation_does_not_wait_on_a_busy_session_lock(poc):
    controller, *_ = poc
    held, release, returned = threading.Event(), threading.Event(), threading.Event()

    def hold():
        with controller.lock:
            held.set()
            release.wait(2)

    owner = threading.Thread(target=hold)
    caller = threading.Thread(target=lambda: (controller.prepare(), returned.set()))
    owner.start()
    try:
        assert held.wait(1)
        caller.start()
        assert returned.wait(1)
    finally:
        release.set()
        owner.join(timeout=2)
        if caller.ident is not None:
            caller.join(timeout=2)


def test_seed_preparation_is_independent_of_an_active_foreground_reader(poc, monkeypatch):
    from yt_playlist.core.activity import check_stopping
    from yt_playlist.core.db_context import RequestRead

    controller, *_ = poc
    entered, continued = threading.Event(), threading.Event()

    def seeds():
        entered.set()
        check_stopping()
        continued.set()

    monkeypatch.setattr(controller, 'join', lambda: None)
    monkeypatch.setattr(controller, 'seeds', seeds)
    with RequestRead(controller.ctx.store).entered():
        controller.prepare()
        assert entered.wait(2) and continued.wait(2)
        _wait(lambda: not controller.preparing)


def test_seed_request_takes_over_from_background_offer(poc, monkeypatch):
    from yt_playlist.core.activity import WorkClosing, check_stopping
    from yt_playlist.core.read_role import is_background_read

    controller, *_ = poc
    started, interrupted = threading.Event(), threading.Event()
    starter_offer = controller.listening.starter_offer

    def hold_background_offer():
        if is_background_read():
            started.set()
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    check_stopping()
                    time.sleep(.005)
            except WorkClosing:
                interrupted.set()
                raise
            return [], None
        return starter_offer()

    monkeypatch.setattr(controller.listening, 'starter_offer', hold_background_offer)
    monkeypatch.setattr(controller, 'join', lambda: None)
    controller.prepare()
    assert started.wait(2)
    offer = controller.seeds()
    assert interrupted.is_set() and offer['tracks'] and offer['menu_id']
    assert controller.offer_id == offer['menu_id']
    _wait(lambda: not controller.preparing)


def _presence_app(controller):
    app = FastAPI()
    app.include_router(build(controller.ctx))
    return app


@pytest.mark.parametrize('kind', ['play', 'now-heartbeat'])
@pytest.mark.parametrize('change', [
    {}, {'paused': True}, {'muted': True}, {'tabMuted': True}, {'volume': 0},
    {'metadataVerified': False}, {'playlist': ''}, {'videoId': ''}, {'title': ''},
])
def test_presence_updates_card_without_preparing_or_rotating_queue(poc, monkeypatch, kind, change):
    controller, _, frames, _, _ = poc
    assert controller.start('v1')['ok']
    wait_for_preparation(controller)
    session = controller.session
    saved = controller.recordings.entries(session)
    before = (session.position, list(session.heard), saved, list(frames))

    def forbidden(*args, **kwargs):
        raise AssertionError('Provider presence must not own app queue work')

    monkeypatch.setattr(controller, 'prepare', forbidden)
    monkeypatch.setattr(controller, 'rotate_recording', forbidden)
    monkeypatch.setattr(controller, 'stop', forbidden)
    bridge = controller.ctx.bridge
    with TestClient(_presence_app(controller)).websocket_connect(
            '/bridge/ws', headers={'origin': EXTENSION_ORIGIN}) as ws:
        ws.send_json({'type': kind, 'title': 'Actual song', 'videoId': 'v3',
                      'playlist': 'ACTUAL_PROVIDER_QUEUE', 'paused': False, **change})
        _wait(lambda: bridge.now_playing is not None)
        assert bridge.now_playing['video_id'] == change.get('videoId', 'v3')
        assert time.monotonic() - bridge.now_playing_seen_at < 2
        # A second sample proves the receive loop remains usable without any
        # fabricated command-completion frame from the extension.
        ws.send_json({'type': 'now-heartbeat', 'title': 'Later actual song', 'videoId': 'v4'})
        _wait(lambda: (bridge.now_playing or {}).get('video_id') == 'v4')

    playback_feedback.drain(controller.ctx.store)
    assert controller.active and not session.stopped_by_user
    assert (session.position, session.heard, controller.recordings.entries(session), frames) == before
