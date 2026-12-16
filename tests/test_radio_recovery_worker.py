"""Provider projection recovery never becomes an On Air launch handshake."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread
import time

from tests.radio_session_support import poc, wait_for_preparation


def test_lost_provider_create_receipt_does_not_hold_or_repeat_the_app_launch(poc):
    radio, remote, frames, _, songs = poc
    remote.fail_after_create = True
    with radio.launch_request('interrupted-provider-create') as launch:
        result = radio.start(songs[0]['video_id'], launch=launch)
    assert result['ok']
    wait_for_preparation(radio)
    session = radio.session
    saved = radio.ctx.store.playlists.device_playlist(session.local_id)
    assert len(saved['entries']) == 3
    assert len(radio.status()['directions']) == 4
    assert remote.creations == 1
    assert radio.ctx.bridge.now_playing is None

    # App receipt reconciliation reads the committed application result. It
    # neither repeats Start nor waits for the independent provider recovery.
    recovered = radio.launch_result('interrupted-provider-create')
    assert recovered['ok'] and recovered['episode_id'] == session.episode_id
    assert [entry['occurrenceId'] for entry in recovered['entries']] == [
        entry['id'] for entry in saved['entries']]
    # Only the outgoing command depends on recovery of the lost receipt.
    deadline = time.monotonic() + 10
    while not frames and time.monotonic() < deadline:
        time.sleep(.01)
    assert frames and radio.ctx.bridge.now_playing is None
    assert remote.creations == 1


def test_provider_recovery_lookup_runs_off_writer_and_cannot_hold_status_or_stop(poc, monkeypatch):
    radio, remote, _, _, songs = poc
    assert radio.start(songs[0]['video_id'])['ok']
    wait_for_preparation(radio)
    session = radio.session
    entered, release = Event(), Event()
    threads = []
    get_playlist = remote.get_playlist

    def held(*args, **kwargs):
        threads.append(current_thread().name)
        entered.set()
        assert release.wait(10), 'Provider observation was not released'
        return get_playlist(*args, **kwargs)

    monkeypatch.setattr(remote, 'get_playlist', held)
    with ThreadPoolExecutor(1) as callers:
        recovery = callers.submit(lambda: radio.work.start_worker(
            lambda: radio.ctx.store.youtube.reconcile_mirror(session.local_id,
                radio.ctx.client_provider()), worker='radio_session').result(10))
        try:
            assert entered.wait(5)
            assert radio.status()['active']
            assert radio.work.submit(lambda: 'next action').result(2) == 'next action'
            assert radio.operation.acquire(blocking=False)
            radio.operation.release()
            assert radio.stop()['ok']
            radio.work.command(lambda: None)
            assert radio.persistence.load()['stopped']
        finally:
            release.set()
        recovery.result(10)
    assert threads and all(name.startswith('worker-reader') for name in threads)
    assert radio.session is session and session.stop.is_set()
    assert remote.creations == 1 and radio.ctx.bridge.now_playing is None
