"""Radio's SQL preflight and projection must leave the ASGI event loop available."""
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, ExitStack, nullcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# Both request-race modules consume the same completed catalog and checkpoint
# storage. SQLite admission, fresh readers and the HTTP concurrency stay real.
from tests.test_radio_start_overlap import poc, radio_schema
from tests.store_fixture_support import without_query_timing
from yt_playlist.core.activity import Activity, check_stopping
from yt_playlist.core.db_reads import MAX_READERS
from yt_playlist.rec import account_growth, growth_access
from yt_playlist.library import vibes_access_composition
from yt_playlist.web.context import Ctx
from yt_playlist.web.radio_state import LaunchAdmission
from yt_playlist.web.database_reads import DatabaseReadMiddleware
from yt_playlist.core.read_role import background_reads
from yt_playlist.web.routes import audio_vibes, radio_session
from yt_playlist.web.routes.bridge import build as bridge_routes


pytestmark = pytest.mark.usefixtures('without_query_timing')


def remote_tracks(remote):
    """Every video the provider playlists hold."""
    return [track['videoId'] for row in remote.playlists.values() for track in row['tracks']]


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """The actual ASGI preflight routes have no application background jobs."""


@pytest.mark.parametrize('route, body', [
    ('start', {'video_id': 'fixture'}),
    ('select', {'proposal_id': 'direction', 'menu_id': 'menu'}),
    ('tune', {'comfort': .5, 'theme': .5, 'energy': .5}),
    ('seen', {'menu_id': 'menu'}),
])
def test_radio_direction_projection_does_not_block_unrelated_requests(file_backed_store, monkeypatch, route, body):
    store = file_backed_store
    artist_id = store.artists.ensure_artist('Artist')
    track = {'video_id': 'fixture', 'artist': 'Artist', 'artist_id': artist_id}
    state = {'ok': True, 'directions': [{'id': 'direction', 'tracks': [track]}]}
    entered = threading.Event()
    read_view = store.read_view

    @contextmanager
    def observed_read_view():
        entered.set()
        with read_view() as reader:
            yield reader

    monkeypatch.setattr(store, 'read_view', observed_read_view)

    def result(*args, **kwargs):
        return state

    class Work(Activity):
        def start_worker(self, command, *, args=(), **_options):
            future = Future()
            future.set_result(command(*args))
            return future

    radio = SimpleNamespace(
        active=True, lock=threading.RLock(), work=Work(), start=result, select=result, tune=result, seen=result,
        seed_menu_is_stale=lambda _: False,
        launch_request=lambda launch_id: nullcontext(LaunchAdmission(launch_id)),
        reserve_tuning=lambda: 1, reserve_action=lambda: 1,
    )
    bridge = SimpleNamespace(begin_playback_intent=lambda: None)
    app = FastAPI()
    app.include_router(radio_session.build(SimpleNamespace(
        store=store, radio=radio, bridge=bridge, now_fn=lambda: 1.,
        background_jobs=SimpleNamespace(requested_playback=lambda *_: None))))

    @app.get('/unrelated')
    async def unrelated():
        return {'ok': True}

    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        with ExitStack() as held_readers:
            for _ in range(MAX_READERS):
                assert store._analytics_readers.acquire(blocking=False)
                held_readers.callback(store._analytics_readers.release)
            pending = pool.submit(client.post, f'/radio/{route}', json=body)
            assert entered.wait(5), 'Radio did not attempt reader admission'
            response = pool.submit(client.get, '/unrelated').result(timeout=5)
            assert response.status_code == 200 and response.json() == {'ok': True}
            assert not pending.done()
        response = pending.result(timeout=5)

    assert response.status_code == 200
    assert response.json() == {'ok': True, 'directions': [{'id': 'direction', 'tracks': [{
        **track, 'artist_links': [{'name': 'Artist', 'artist_id': artist_id, 'href': f'/artist?artist_id={artist_id}'}],
    }]}]}


def test_radio_status_projects_directions_while_background_readers_are_occupied(file_backed_store):
    store = file_backed_store
    artist_id = store.artists.ensure_artist('Artist')
    track = {'video_id': 'fixture', 'artist': 'Artist', 'artist_id': artist_id}
    state = {'active': True, 'directions': [{'id': 'direction', 'tracks': [track]}]}
    radio = SimpleNamespace(prepare=lambda: None, state=lambda: state)
    app = FastAPI()
    app.include_router(radio_session.build(SimpleNamespace(store=store, radio=radio)))
    app.add_middleware(DatabaseReadMiddleware, store=store)

    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        with background_reads(), ExitStack() as readers:
            for _ in range(MAX_READERS - 1):
                readers.enter_context(store.read_view())
            response = pool.submit(client.get, '/radio/status').result(timeout=3)

    assert response.status_code == 200
    proposed, = response.json()['directions'][0]['tracks']
    assert proposed['artist_links'] == [
        {'name': 'Artist', 'artist_id': artist_id, 'href': f'/artist?artist_id={artist_id}'},
    ]


def test_audio_restore_and_radio_starter_ignore_occupied_background_readers(file_backed_store, monkeypatch):
    store = file_backed_store
    restoring = threading.Event()
    read_view = store.read_view

    @contextmanager
    def observe_restore(**options):
        if options.get('pinned'):
            restoring.set()
        with read_view(**options) as reader:
            yield reader

    def card_state(run_id, video_id):
        return {'run_id': run_id}

    def starter():
        with store.read_view():
            return {'tracks': [{'video_id': 'seed'}], 'menu_id': 'offer'}

    monkeypatch.setattr(Ctx, 'audio_capture', lambda *args, **kwargs: SimpleNamespace(state=card_state))
    monkeypatch.setattr(store, 'read_view', observe_restore)
    ctx = SimpleNamespace(store=store, radio=SimpleNamespace(work=Activity(), seeds=starter),
                          templates=SimpleNamespace(env=SimpleNamespace(globals={})))
    app = FastAPI()
    app.include_router(radio_session.build(ctx))
    app.include_router(audio_vibes.build(ctx))
    app.add_middleware(DatabaseReadMiddleware, store=store)
    run_id = str(uuid4())

    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        with background_reads(), ExitStack() as readers:
            for _ in range(MAX_READERS - 1):
                readers.enter_context(store.read_view())
            pending = pool.submit(client.get, '/audio-vibes/runs/' + run_id)
            assert restoring.wait(3)
            response = pool.submit(client.get, '/radio/seeds').result(timeout=3)
            assert response.json()['tracks'] == [{'video_id': 'seed'}]
            assert pending.result(timeout=3).json() == {'run_id': run_id}


@pytest.mark.parametrize('phase', ['seed_resolution', 'start_access', 'tune_access'])
def test_radio_preflight_leaves_status_and_unrelated_requests_available(poc, monkeypatch, phase):
    controller, remote, frames, *_ = poc
    controller.ctx.bridge.resumable_player = None
    entered, release = threading.Event(), threading.Event()
    controller.ctx.store.settings.set_setting('onboard_listening_format', 'radio')
    offer = controller.seeds()
    body = {'video_id': offer['tracks'][0]['video_id'], 'menu_id': offer['menu_id'], 'launch_id': 'held-start'}
    endpoint = '/radio/start'

    def held(target):
        def call(*args, **kwargs):
            entered.set()
            assert release.wait(5), 'The test did not release Radio preflight'
            return target(*args, **kwargs)
        return call

    if phase == 'seed_resolution':
        catalog = controller.ctx.store.radio_catalog
        monkeypatch.setattr(catalog, 'recording_details', held(catalog.recording_details))
        monkeypatch.setattr(catalog, 'details', held(catalog.details))
    else:
        if phase == 'start_access':
            monkeypatch.setattr(account_growth, 'retained_access', held(lambda *args, **kwargs: True))
            controller.ctx.store.settings.set_setting('onboard_listening_format', 'library')
        else:
            monkeypatch.setattr(account_growth, 'retained_access', held(lambda *args: True))
            monkeypatch.setattr(account_growth, 'view', lambda *args, **kwargs: pytest.fail('Full journey read during tuning'))
            assert controller.start()['ok']
            endpoint = '/radio/tune'
            body = {'comfort': .5, 'theme': .5, 'energy': .8}

    app = FastAPI()
    app.include_router(radio_session.build(controller.ctx))
    app.include_router(bridge_routes(controller.ctx))

    @app.get('/unrelated')
    async def unrelated():
        return {'ok': True}

    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        if phase != 'tune_access':
            # Network ordering can deliver Cancel before Start admission.
            assert client.post('/radio/stop', json={'launch_id': 'cancelled-before-admission'}).json()['ok']
            assert not client.post(endpoint, json={**body, 'launch_id': 'cancelled-before-admission'}).json()['ok']
            assert not entered.is_set() and not remote_tracks(remote)
        starting = pool.submit(client.post, endpoint, json=body)
        try:
            assert entered.wait(2), 'Radio did not reach the selected preflight boundary'
            # All calls share TestClient's single ASGI event loop. A synchronous
            # preflight in an async endpoint prevents even unrelated HTTP work.
            for path in ('/unrelated', '/radio/status', '/bridge/status'):
                response = pool.submit(client.get, path).result(timeout=.5)
                assert response.status_code == 200, response.text
            if phase != 'tune_access':
                stopped = pool.submit(client.post, '/radio/stop', json={'launch_id': body['launch_id']}).result(timeout=.5)
                assert stopped.json()['ok']
                assert stopped.json()['stopping']
        finally:
            release.set()
            response = starting.result(timeout=5)
        assert response.status_code == 200, response.text
        assert response.json()['ok'] == (phase == 'tune_access'), response.text
        if phase != 'tune_access':
            assert not remote_tracks(remote)
            assert not client.get('/radio/status').json().get('stopping')
            assert not client.post(endpoint, json=body).json()['ok']
            # An old Cancel must not touch the next launch while its preflight
            # is pending, or after its session owns the confirmed handoff.
            entered.clear()
            release.clear()
            fresh = pool.submit(client.post, endpoint, json={**body, 'launch_id': 'fresh-start'})
            try:
                assert entered.wait(2)
                serial = controller.tuning_serial
                for old_id in ('cancelled-before-admission', body['launch_id']):
                    state = client.post('/radio/stop', json={'launch_id': old_id}).json()
                    assert state['ok'] and state['starting'] and not state['stopping']
                    assert controller.tuning_serial == serial
                    assert not client.post(endpoint, json={**body, 'launch_id': old_id}).json()['ok']
                    assert controller.tuning_serial == serial
            finally:
                release.set()
                response = fresh.result(timeout=5)
            assert response.json()['ok'], response.text
            session = controller.session
            assert session.launch_id == 'fresh-start'
            assert not frames
            for old_id in ('cancelled-before-admission', body['launch_id']):
                state = client.post('/radio/stop', json={'launch_id': old_id}).json()
                assert state['ok'] and state['active'] and state['launch_id'] == 'fresh-start'
                assert controller.session is session and not session.stop.is_set()
                assert not session.stopped_by_user and not frames
                assert controller.tuning_serial == serial
            # Identified cancellation and legacy global Stop both retain their
            # existing meaning for the current owner.
            state = client.post('/radio/stop', json={'launch_id': 'fresh-start'}).json()
            assert state['ok'] and not state['active'] and session.stopped_by_user
            assert client.post('/radio/stop').json()['ok']
    # The launch saves its queue locally; the extension, not this request, writes YouTube.
    assert any(row.track_count for row in controller.ctx.store.playlists.get_playlists())


def test_stop_cancels_live_playback_without_waiting_for_checkpoint_writer(poc):
    controller, *_ = poc
    assert controller.work.command(controller.start)['ok']
    session = controller.session
    entered, release = threading.Event(), threading.Event()

    def held_worker():
        with controller.ctx.store._lock:
            entered.set()
            assert release.wait(5)

    pending = controller.work.coordinator.submit(held_worker)
    app = FastAPI()
    app.include_router(radio_session.build(controller.ctx))
    app.add_middleware(DatabaseReadMiddleware, store=controller.ctx.store)
    try:
        assert entered.wait(2)
        with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as requests:
            try:
                result = requests.submit(client.post, '/radio/stop', json={
                    'episode_id': session.episode_id}).result(timeout=.5)
                assert result.status_code == 200 and result.json()['ok']
                assert session.stop.is_set() and session.stopped_by_user
                assert not result.json()['active']
            finally:
                release.set()
        pending.result(timeout=2)
        controller.work.command(lambda: None)
        assert controller.persistence.load()['stopped']
    finally:
        release.set()


def test_access_rejection_does_not_create_a_playlist(poc, monkeypatch):
    controller, remote, frames, *_ = poc
    monkeypatch.setattr(account_growth, 'retained_access', lambda *args, **kwargs: False)
    app = FastAPI()
    app.include_router(radio_session.build(controller.ctx))
    with TestClient(app) as client:
        response = client.post('/radio/start', json={'video_id': 'v1'})
    assert response.status_code == 409
    assert 'journey' in response.json()['detail']
    assert not remote_tracks(remote) and not frames
    assert not controller.state()['active']
