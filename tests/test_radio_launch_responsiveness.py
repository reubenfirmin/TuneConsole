"""Launch owns preparation; a silent extension cannot hold up its streams."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread

import pytest

from tests.radio_session_support import poc, wait_for_preparation


@pytest.mark.parametrize('stop', [False, True])
def test_initial_direction_jobs_leave_status_stop_and_frontend_available(poc, monkeypatch, stop):
    controller, _, _, _, songs = poc
    entered, release = Event(), Event()
    threads = []
    prepare = controller.listening.prepare_direction

    def held(*args, **kwargs):
        threads.append(current_thread().name)
        entered.set()
        assert release.wait(10), 'Initial stream planning was not released'
        return prepare(*args, **kwargs)

    monkeypatch.setattr(controller.listening, 'prepare_direction', held)
    try:
        result = controller.start(songs[0]['video_id'])
        assert result['ok'] and result['entries'][0]['videoId'] == songs[0]['video_id']
        assert entered.wait(5), 'Launch did not independently schedule preparation'
        session = controller.session
        with ThreadPoolExecutor(2) as pool:
            state = pool.submit(controller.status).result(2)
            assert state['active'] and state['episode_id'] == session.episode_id
            assert controller.work.submit(lambda: 'next action').result(2) == 'next action'
            assert controller.operation.acquire(blocking=False)
            controller.operation.release()
            assert controller.ctx.bridge.now_playing is None
            if stop:
                assert pool.submit(controller.stop).result(2)['ok']
                controller.work.command(lambda: None)
                assert controller.persistence.load()['stopped']
    finally:
        release.set()
    wait_for_preparation(controller)
    assert threads and all(name.startswith('worker-reader') for name in threads)
    if stop:
        assert session.stop.is_set() and not controller.status()['active']
        assert not any(session.directions.slots), 'A cancelled initial job published late'
    else:
        assert len(controller.status()['directions']) == 4
        assert all(branch['tracks'] for branch in controller.status()['directions'])
    assert controller.ctx.bridge.now_playing is None


def test_launch_fills_saved_queue_and_streams_without_any_playing_report(poc):
    controller, _, frames, workers, songs = poc
    result = controller.start(songs[0]['video_id'])
    assert result['ok']
    wait_for_preparation(controller)
    session = controller.session
    saved = controller.ctx.store.playlists.device_playlist(session.local_id)
    assert len(saved['entries']) == 3
    assert saved['entries'][0]['identity_key'] == songs[0]['key']
    assert len(controller.status()['directions']) == 4
    assert all(len(branch['tracks']) == 6 for branch in controller.status()['directions'])
    assert session.position == -1 and session.heard == []
    assert any(options['name'].startswith('radio-session-') for _, options in workers)
    assert any(frame.get('type') == 'radio-session' and len(frame['videoIds']) == 3
               for frame in frames)
    assert controller.ctx.bridge.now_playing is None
    assert controller.ctx.store.history.play_events_since(0) == []
