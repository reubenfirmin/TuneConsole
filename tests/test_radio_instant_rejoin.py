"""An established saved session rejoins without preparing another candidate model."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.radio_session_support import (
    completed_poc as poc, completed_radio_schema, completed_radio_store, play,
    controlled_radio_checkpoints,
)
from tests.store_fixture_support import without_query_timing
from tests.template_support import web_templates
from yt_playlist.rec.radio_restored import RestoredCandidates
from yt_playlist.web import radio_session
from yt_playlist.web.radio_session import PlaylistRadio
from yt_playlist.web.routes.radio_session import build as radio_routes


pytestmark = pytest.mark.usefixtures('without_query_timing', 'controlled_radio_checkpoints')


def saved_session(poc):
    controller, remote, frames, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v2')
    # The saved queue can finish before the original controller publishes it.
    # Take the before/after baseline only once its last append is visible.
    expected = [track['video_id'] for track in controller.session.tracks]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        mirror = next(iter(remote.playlists.values()), None)
        if (mirror and [t['videoId'] for t in mirror['tracks']] == expected
                and any(frame.get('videoIds') == expected for frame in frames)):
            break
        time.sleep(.01)
    else:
        pytest.fail('Original controller did not publish the saved queue')
    controller.work.command(controller.stop_workers)
    controller._persist(controller.session)
    return controller, remote, frames


def output_state(remote, frames):
    return deepcopy(remote.playlists), remote.writes, list(frames)


def history_identity(state):
    return [(row['key'], row.get('recording_id'), row['radio_position'])
            for row in state['history']]


def test_verified_saved_session_is_useful_before_controller_reattachment(poc):
    controller, *_ = saved_session(poc)
    restored = PlaylistRadio(controller.ctx)
    state = restored.bootstrap()['state']
    assert state['active'] and state['tracks'] and state['directions']
    assert not state.get('resolving'), 'Confirmed saved playback must not wait for model preparation'


def test_rejoin_and_saved_direction_selection_do_not_build_candidates(poc, monkeypatch):
    controller, remote, frames = saved_session(poc)
    before = controller.status()
    remote_before = output_state(remote, frames)

    def forbidden(*args, **kwargs):
        raise AssertionError('Rejoining must not rebuild the candidate model')

    monkeypatch.setattr(radio_session, 'RadioCandidates', forbidden)
    restored = PlaylistRadio(controller.ctx)
    # Reattachment can request future reader work. Hold that independent job
    # here so this assertion isolates the saved menu and its command path.
    monkeypatch.setattr(restored.queue, 'prepare', lambda session: None)
    monkeypatch.setattr(restored.queue.directions, 'request', lambda *args, **kwargs: None)
    state = restored.join()
    assert state['active'] and not state['starting']
    assert history_identity(state) == history_identity(before)
    assert state['directions'] == before['directions']
    assert state['menu_id'] == before['menu_id']
    restored._refresh_now(restored.session)
    assert not restored.session.now_refreshing
    branch = state['directions'][2]
    current = restored.recordings.entries(restored.session)[restored.session.position]
    result = restored.select(branch['id'], state['menu_id'])
    assert result['ok']
    assert restored.session.directions.active == branch['slot']
    assert restored.recordings.entries(restored.session)[restored.session.position] == current
    assert restored.session.tracks[restored.session.position + 1]['key'] == branch['tracks'][0]['key']
    assert restored.stop()['ok']
    assert not any(frame['type'] == 'navigate' for frame in frames[len(remote_before[2]):])


@pytest.mark.parametrize('action', ['stop', 'select'])
def test_future_candidate_loading_does_not_block_the_restored_menu(poc, monkeypatch, action):
    controller, remote, frames = saved_session(poc)
    factory = radio_session.RadioCandidates
    entered, release = threading.Event(), threading.Event()

    def held_factory(*args, **kwargs):
        entered.set()
        assert release.wait(10), 'Candidate loading was not released'
        return factory(*args, **kwargs)

    monkeypatch.setattr(radio_session, 'RadioCandidates', held_factory)
    restored = PlaylistRadio(controller.ctx)
    state = restored.join()
    before = output_state(remote, frames)
    with ThreadPoolExecutor(max_workers=2) as pool:
        loading = pool.submit(restored.session.candidates.planning_model)
        try:
            assert entered.wait(3)
            live = pool.submit(restored.status).result(timeout=2)
            assert live['directions'] == state['directions']
            if action == 'stop':
                assert pool.submit(restored.stop).result(timeout=2)['ok']
            else:
                branch = live['directions'][2]
                result = pool.submit(restored.select, branch['id'], live['menu_id']).result(timeout=2)
                assert result['ok'] and restored.session.directions.active == branch['slot']
            assert not any(frame['type'] == 'navigate' for frame in frames[len(before[2]):])
        finally:
            release.set()
            loading.result(timeout=5)
    assert not any(frame['type'] == 'navigate' for frame in frames)


def test_failed_candidate_loading_preserves_saved_metadata_and_can_retry():
    track = {'key': 'saved|artist', 'video_id': 'saved'}
    calls = []
    model = SimpleNamespace(modes={'current': {}}, retain=lambda tracks: calls.append(tracks))

    def factory(*args, **kwargs):
        calls.append('load')
        if calls == ['load']:
            raise RuntimeError('Preparation interrupted')
        return model

    restored = RestoredCandidates(object(), lambda: 1, {}, factory)
    restored.retain([track])
    with pytest.raises(RuntimeError, match='Preparation interrupted'):
        _ = restored.modes
    assert not restored.model_ready
    assert restored.by_video == {'saved': track}
    assert restored.modes == {'current': {}} and restored.model_ready
    assert calls == ['load', 'load', [track]]
    assert calls[-1][0] is not track, 'Hydration must not mutate the published track metadata'


def test_observed_recording_does_not_wait_for_cold_model_construction():
    from yt_playlist.core.worker_coordinator import WorkerCoordinator

    entered, release = threading.Event(), threading.Event()
    retained = []
    model = SimpleNamespace(retain=retained.extend)

    def factory(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return model

    restored = RestoredCandidates(object(), lambda: 1, {}, factory)
    coordinator = WorkerCoordinator()
    loading = coordinator.submit(restored.planning_model)
    track = {'key': 'newly-observed', 'video_id': 'video'}
    try:
        assert entered.wait(2)
        with ThreadPoolExecutor(max_workers=1) as requests:
            try:
                requests.submit(restored.retain, [track]).result(timeout=2)
                assert restored.by_video == {'video': track}
                assert not restored.model_ready
            finally:
                release.set()
        assert loading.result(timeout=2) is model
        assert retained == [track] and retained[0] is not track
    finally:
        release.set()
        coordinator.shutdown()
        assert coordinator.join(2)


@pytest.mark.parametrize('loading', [False, True])
def test_candidate_hydration_does_not_hold_metadata_publication_lock(loading):
    """A stream writer can publish while another retain waits for its reader."""
    entered, release = threading.Event(), threading.Event()
    retained = []
    reader_track = {'key': 'reader', 'video_id': 'reader-video'}
    writer_track = {'key': 'writer', 'video_id': 'writer-video'}

    def retain(tracks):
        if any(track['key'] == 'reader' for track in tracks):
            entered.set()
            assert release.wait(5)
        retained.extend(tracks)

    model = SimpleNamespace(retain=retain)
    restored = RestoredCandidates(object(), lambda: 1, {}, lambda *a, **kw: model)
    if loading:
        restored.retain([reader_track])
    else:
        restored.planning_model()
    with ThreadPoolExecutor(max_workers=2) as requests:
        reading = requests.submit(restored.planning_model if loading else restored.retain,
                                  *(() if loading else ([reader_track],)))
        try:
            assert entered.wait(2)
            requests.submit(restored.retain, [writer_track]).result(timeout=2)
        finally:
            release.set()
        reading.result(timeout=2)
    assert {track['key'] for track in retained} == {'reader', 'writer'}


@pytest.mark.parametrize('action', ['stop', 'select', 'seen', 'history'])
def test_saved_view_controls_work_before_background_reattachment(poc, monkeypatch, action):
    controller, remote, frames = saved_session(poc)
    before = output_state(remote, frames)

    def forbidden(*args, **kwargs):
        raise AssertionError('Saved controls must not build the candidate model')

    monkeypatch.setattr(radio_session, 'RadioCandidates', forbidden)
    restored = PlaylistRadio(controller.ctx)
    monkeypatch.setattr(restored.queue, 'prepare', lambda session: None)
    monkeypatch.setattr(restored.queue.directions, 'request', lambda *args, **kwargs: None)
    state = restored.bootstrap()['state']
    assert restored.session is None and state['active']
    branch = state['directions'][2]
    if action == 'stop':
        assert restored.stop()['ok']
        restored.work.command(lambda: None)
        assert restored.persistence.load()['stopped']
    elif action == 'select':
        result = restored.select(branch['id'], state['menu_id'])
        assert result['ok']
        assert restored.session.directions.active == branch['slot']
    elif action == 'seen':
        assert restored.seen(state['menu_id'])['ok']
    else:
        controller.ctx.radio = restored
        controller.ctx.templates = web_templates()
        app = FastAPI()
        app.include_router(radio_routes(controller.ctx))
        with TestClient(app) as client:
            response = client.get('/radio/playlist')
        assert response.status_code == 200
        assert all(f'data-vid="{track["video_id"]}"' in response.text for track in state['history'])
        assert restored.session is None
    if action != 'select':
        assert output_state(remote, frames) == before
    assert not any(frame['type'] == 'navigate' for frame in frames[len(before[2]):])
