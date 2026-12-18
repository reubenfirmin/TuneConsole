"""Spotify route checks must finish owned work before releasing their Store."""
import json
import threading
from types import SimpleNamespace

import pytest

from tests.conftest import FakeClient, _track
from tests.web.test_spotify_data_route import (
    _managed_clients, _select_library, _wait_for_library_job,
    spotify_clients,
)
from yt_playlist.composition.spotify_transfer_composition import commands
from yt_playlist.web.app import create_app
from tests.spotify_import_support import save_job


@pytest.fixture(autouse=True)
def spotify_routes_only(monkeypatch):
    from fastapi import APIRouter
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, setup

    # These cases own import work, shutdown and storage lifetimes. Route
    # composition is covered by test_spotify_data_route and test_web.
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [setup.build(ctx), app_update.build(ctx)])
    monkeypatch.setattr(webapp, 'build_bridge_route', lambda ctx: APIRouter())
    monkeypatch.setattr(webapp, '_install_idle_shutdown', lambda *a: None)
    monkeypatch.setattr('yt_playlist.providers.spotify.track_metadata', lambda uri: None)


def _blocked_job(store, open_client, phase, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    class BlockingClient(FakeClient):
        worker = None

        def block(self):
            self.worker = threading.current_thread()
            entered.set()
            assert release.wait(10), "The test did not release the Spotify worker"

        def search(self, query, filter="songs", **options):
            if phase == 'matching':
                self.block()
            return super().search(query, filter, **options)

    identity = store.accounts.upsert_account('Main', None, True)
    remote = BlockingClient(search_results=[_track('yt', 'Song', 'Artist')],
                            catalog={'yt': _track('yt', 'Song', 'Artist')})
    if phase == 'writing':
        save = store.playlists.save_import_selection

        def blocked_save(*args, **kwargs):
            remote.block()
            return save(*args, **kwargs)

        monkeypatch.setattr(store.playlists, 'save_import_selection', blocked_save)
    web = open_client(create_app(store, lambda: {identity: remote}, now_fn=lambda: 1000,
                                 background_work=False), base_url='http://127.0.0.1:8123')
    token, _ = _select_library(web)
    response = web.post('/import/spotify-library/start', data={
        'selection_token': token, 'identity_id': identity, 'playlist_index': '0'})
    assert response.status_code == 200
    return web, remote, entered, release


@pytest.mark.parametrize('phase', ['matching', 'writing'])
def test_job_wait_is_bounded_and_reads_only_after_slow_worker_finishes(store, spotify_clients, monkeypatch, phase):
    from tests.web import test_spotify_data_route as support

    web, remote, entered, release = _blocked_job(store, spotify_clients, phase, monkeypatch)
    reads = []
    original = store.settings.get_setting

    def observe_read(*args, **kwargs):
        if threading.current_thread() is threading.main_thread():
            reads.append(web.app.state.ctx.work.active)
        return original(*args, **kwargs)

    try:
        assert entered.wait(3)
        monkeypatch.setattr(store.settings, 'get_setting', observe_read)
        worker_name = 'spotify_transfer'
        with pytest.raises(AssertionError, match=worker_name):
            _wait_for_library_job(web, timeout=.03)
        assert reads == []
        assert remote.worker.is_alive()
        # Cross the former polling deadline without spending 2.1 seconds on a
        # timer. The provider stays blocked until the actual work wait begins;
        # its real completion signal still gates the subsequent SQLite read.
        clock = [0.]
        monkeypatch.setattr(support, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
        wait = web.app.state.ctx.work.wait
        waits = []

        def finish(timeout):
            waits.append(timeout)
            assert remote.worker.is_alive() and reads == []
            clock[0] += 2.1
            release.set()
            return wait(timeout)

        with monkeypatch.context() as waiting:
            waiting.setattr(web.app.state.ctx.work, 'wait', finish)
            job = _wait_for_library_job(web)
        assert job['status'] == 'done'
        assert reads == [()]
        assert waits == [30.] and clock[0] == 2.1
        if phase == 'writing':
            assert job['report']['playlists_partial'] == 1
            assert not remote.created and len(store.playlists.get_playlists()) == 1
    finally:
        release.set()
    assert web.app.state.ctx.work.wait(3)
    assert not web.app.state.ctx.work.active
    assert not commands(web.app.state.ctx).reports.running


@pytest.mark.parametrize('phase', ['matching', 'writing'])
def test_failed_body_drains_spotify_work_and_closes_http_before_store(store, phase, monkeypatch):
    stop_observer, shutdown_seen = threading.Event(), threading.Event()
    observer = None
    release = None
    try:
        with pytest.raises(AssertionError, match='Controlled route assertion'):
            with _managed_clients() as open_client:
                web, remote, entered, release = _blocked_job(store, open_client, phase, monkeypatch)

                def release_during_shutdown():
                    while web.app.state.ctx.work.accepting:
                        if stop_observer.wait(.005):
                            return
                    shutdown_seen.set()
                    release.set()

                observer = threading.Thread(target=release_during_shutdown)
                observer.start()
                assert entered.wait(3)
                raise AssertionError('Controlled route assertion')
    finally:
        stop_observer.set()
        if release is not None:
            release.set()
        if observer is not None:
            observer.join(3)
    assert shutdown_seen.is_set()
    assert not observer.is_alive()
    remote.worker.join(3)
    assert not remote.worker.is_alive()
    assert web.is_closed
    assert not web.app.state.ctx.work.active
    assert not web.app.state.ctx.spotify_import_lock.locked()
    job = json.loads(store.settings.get_setting('spotify_library_import_job'))
    assert job['status'] == ('done' if phase == 'writing' else 'queued')
    assert job['source']['playlists'][0]['name'] == 'Imported mix'
    if phase == 'writing':
        assert job['report']['tracks_imported'] == 1 and not remote.created
        assert len(store.playlists.get_playlists()) == 1


@pytest.mark.parametrize('status', [None, 'queued', 'running'])
def test_idle_work_tracker_does_not_hide_an_unfinished_or_missing_job(store, spotify_clients, status):
    identity = store.accounts.upsert_account('Main', None, True)
    web = spotify_clients(create_app(store, lambda: {}, background_work=False))
    # Let lifespan's startup Spotify import recovery finish before seeding the
    # synthetic unfinished job row this test asserts on.
    web.app.state.ctx.work.coordinator.submit(lambda: None, name='drain startup recovery').result(3)
    if status is not None:
        save_job(store, {'status': status, 'account_id': identity, 'started_at': 1000})
    with pytest.raises(AssertionError, match='without a finished job'):
        _wait_for_library_job(web, timeout=.1)


def test_settled_job_read_obeys_remaining_lock_deadline(store, spotify_clients):
    web = spotify_clients(create_app(store, lambda: {}, background_work=False))
    web.app.state.ctx.work.start_worker(lambda: None).result(3)
    assert web.app.state.ctx.work.wait(3)
    entered, release = threading.Event(), threading.Event()

    def hold_store():
        with store._lock:
            entered.set()
            assert release.wait(3)

    holder = threading.Thread(target=hold_store)
    holder.start()
    try:
        assert entered.wait(1)
        with pytest.raises(AssertionError, match='before the deadline'):
            _wait_for_library_job(web, timeout=.03)
    finally:
        release.set()
        holder.join(3)
    assert not holder.is_alive()
