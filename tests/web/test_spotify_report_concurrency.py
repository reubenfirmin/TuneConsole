"""An in-flight album operation owns its report until its provider work settles."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import json
import re
import threading
import time

from fastapi.testclient import TestClient
import pytest

from tests.test_spotify_album_import import AlbumClient, album_zip
from tests.home_fixture_support import home_page_bytecode, without_metadata_providers
from tests.store_fixture_support import file_consumer_store as store
from tests.web.test_spotify_data_route import (
    _import_library, _pristine_current_schema, _select_library, _wait_for_library_job,
    spotify_routes,
)
from yt_playlist.composition.spotify_transfer_composition import commands
from yt_playlist.library.spotify_library import import_spotify_library, load_spotify_library, SPOTIFY_REPORT_SCHEMA
from yt_playlist.web.app import create_app
from tests import spotify_import_support as spotify_import
from tests.spotify_import_support import JOB_KEY, save_job
from yt_playlist.core.worker_coordinator import BACKGROUND, checkpoint


def provider_wait(event):
    # Production Bridge waits hand off on this same coordinator thread.
    deadline = time.monotonic() + 5
    while not event.wait(.025):
        assert time.monotonic() < deadline, 'The test did not release the provider'
        checkpoint()

def test_running_import_rejects_delete_or_replacement(store):
    first = store.accounts.upsert_account("First", None, True)
    second = store.accounts.upsert_account("Second", None, False)
    entered, release = threading.Event(), threading.Event()

    class HeldClient(AlbumClient):
        def rate_playlist(self, playlist_id, rating):
            entered.set()
            provider_wait(release)
            return super().rate_playlist(playlist_id, rating)

    remote, other_remote = HeldClient(), AlbumClient()
    app = create_app(store, lambda: {first: remote, second: other_remote}, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1:8123') as web:
        token, _ = _select_library(web, album_zip("One"))
        replacement, _ = _select_library(web, album_zip("Two"))
        try:
            assert web.post("/import/spotify-library/start", data={
                "selection_token": token, "identity_id": first, "include_albums": "on"}).status_code == 200
            assert entered.wait(3)
            # Recovery may get its writer turn after Start has admitted the import.
            ctx = app.state.ctx
            ctx.work.schedule('delayed recovery', commands(ctx).reports.recover, parallel=True).result(3)
            assert spotify_import.load_job(store)['status'] == 'running'
            for path, data in (
                ("delete-report", {}),
                ("dismiss", {}),
                ("start", {"selection_token": replacement, "identity_id": second, "include_albums": "on"}),
            ):
                assert web.post("/import/spotify-library/" + path, data=data,
                                follow_redirects=False).status_code == 409
            assert spotify_import.load_job(store)["account_id"] == first
        finally:
            release.set()
        assert _wait_for_library_job(web)["report"]["albums_imported"] == 1
        assert remote.album_ratings == [("OLAK-One", "LIKE")] and other_remote.album_ratings == []
        assert web.post("/import/spotify-library/start", data={
            "selection_token": replacement, "identity_id": second, "include_albums": "on"}).status_code == 200
        job = _wait_for_library_job(web)
        assert job["report"]["albums_imported"] == 1
        assert spotify_import.load_job(store)["account_id"] == second
        assert other_remote.album_ratings == [("OLAK-Two", "LIKE")]

@pytest.mark.parametrize("handoff", ["completed", "replacement", "deleted"])
def test_status_poll_preserves_report_completed_or_replaced_during_its_read(store, monkeypatch, handoff):
    first = store.accounts.upsert_account("First", None, True)
    second = store.accounts.upsert_account("Second", None, False)
    provider_entered, finish_provider = threading.Event(), threading.Event()
    poll_read, finish_poll = threading.Event(), threading.Event()

    class BlockingClient(AlbumClient):
        def rate_playlist(self, playlist_id, rating):
            provider_entered.set()
            provider_wait(finish_provider)
            return super().rate_playlist(playlist_id, rating)

    remote, next_remote = BlockingClient(), AlbumClient()
    app = create_app(store, lambda: {first: remote, second: next_remote},
                     now_fn=lambda: 1000, background_work=False)
    web = TestClient(app, base_url="http://127.0.0.1:8123")
    other = TestClient(app, base_url="http://127.0.0.1:8123")
    token, _ = _select_library(web, album_zip("One"))
    selection, _ = _select_library(other, album_zip("Two"))
    reports = commands(app.state.ctx).reports
    original_load = spotify_import.load_job
    owner_load = reports.load

    def delayed_read():
        captured = owner_load()
        if captured and captured.get("status") in spotify_import.ACTIVE_STATUSES and not poll_read.is_set():
            poll_read.set()
            assert finish_poll.wait(5), "The test did not release the status poll"
        return captured

    assert web.post("/import/spotify-library/start", data={
        "selection_token": token, "identity_id": first, "include_albums": "on"}).status_code == 200
    try:
        assert provider_entered.wait(3), "The import did not reach the album save"
        monkeypatch.setattr(reports, 'load', delayed_read)
        with ThreadPoolExecutor(max_workers=1) as pool:
            polling = pool.submit(other.get, "/import/spotify-library/status")
            try:
                assert poll_read.wait(3), "The status poll did not capture the running job"
                # Polling while the worker owns the import stays read-only and returns promptly.
                active = web.get("/import/spotify-library/status")
                assert active.status_code == 200 and "HX-Redirect" not in active.headers
                assert original_load(store)["status"] == "running"
                finish_provider.set()
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    completed = original_load(store)
                    if completed["status"] == "done" and not reports.running:
                        break
                    time.sleep(.01)
                assert completed["status"] == "done"
                assert not reports.running
                assert completed["report"]["albums_imported"] == 1
                retry_markers = store.settings.get_setting(f"spotify_library_imported_albums:{first}")
                assert retry_markers
                if handoff == "replacement":
                    assert web.post("/import/spotify-library/start", data={
                        "selection_token": selection, "identity_id": second,
                        "include_albums": "on"}).status_code == 200
                    latest = _wait_for_library_job(web)
                    assert latest["status"] == "done" and latest["account_id"] == second
                    assert original_load(store)["account_id"] == second
                elif handoff == "deleted":
                    assert web.post("/import/spotify-library/delete-report",
                                    follow_redirects=False).status_code == 303
                expected = original_load(store)
            finally:
                finish_poll.set()
            response = polling.result(timeout=3)
            # A read can return its captured running state. It cannot repair or
            # overwrite a report that completed while the response was paused.
            assert response.status_code == 200
            assert 'HX-Redirect' not in response.headers
            latest_response = other.get('/import/spotify-library/status')
            assert latest_response.status_code == (204 if handoff == 'deleted' else 200)
            if handoff != 'deleted':
                assert latest_response.headers['HX-Redirect'] == '/import/spotify-library/report'
    finally:
        finish_provider.set()
        finish_poll.set()

    assert original_load(store) == expected
    assert remote.album_ratings == [("OLAK-One", "LIKE")]
    assert next_remote.album_ratings == ([("OLAK-Two", "LIKE")] if handoff == "replacement" else [])
    assert len(store.collection.get_saved_albums(account_id=first)) == 1
    assert store.settings.get_setting(f"spotify_library_imported_albums:{first}") == retry_markers


@pytest.mark.parametrize("status", ["queued", "running"])
def test_startup_recovers_a_genuinely_interrupted_import_and_poll_is_read_only(store, status):
    identity = store.accounts.upsert_account("Destination", None, True)
    previous = {"status": status, "account_id": identity, "started_at": 900,
                "source": load_spotify_library(album_zip("One"))}
    save_job(store, previous)
    before = store.settings.repository.import_job_document()
    app = create_app(store, lambda: {identity: AlbumClient()}, now_fn=lambda: 1000,
                     background_work=False)
    with TestClient(app, base_url="http://127.0.0.1:8123") as web:
        app.state.ctx.work.coordinator.call(lambda: None, priority=BACKGROUND)
        recovered = spotify_import.load_job(store)
        after = store.settings.repository.import_job_document()
        assert after['revision'] != before['revision']
        for key in ('id', 'recovery_filename', 'recovery_digest', 'recovery_bytes'):
            assert after[key] == before[key]
        assert recovered['source'] == previous['source']
        assert recovered["status"] == "error" and recovered["finished_at"] == 1000
        assert recovered["account_id"] == identity and recovered["started_at"] == 900
        assert web.get("/import/spotify-library/status").status_code == 200
        assert spotify_import.load_job(store) == recovered


def test_resume_queued_during_startup_recovery_keeps_the_writer_available(store, monkeypatch):
    identity = store.accounts.upsert_account('Destination', None, True)
    save_job(store, {'status': 'running', 'account_id': identity,
                     'source': load_spotify_library(album_zip('One'))})
    remote = AlbumClient()
    app = create_app(store, lambda: {identity: remote}, background_work=False)
    ctx = app.state.ctx
    transfer = commands(ctx)
    entered, resume_queued, release = threading.Event(), threading.Event(), threading.Event()
    save = store.settings.save_spotify_import_header
    submit = ctx.work.submit

    def pause_recovery(job):
        assert ctx.work.coordinator.writing
        assert not transfer.reports.lock.locked()
        entered.set()
        assert release.wait(10)
        return save(job)

    def track_submission(target, *args, **kwargs):
        future = submit(target, *args, **kwargs)
        if args and args[0] == transfer.start:
            resume_queued.set()
        return future

    monkeypatch.setattr(store.settings, 'save_spotify_import_header', pause_recovery)
    monkeypatch.setattr(ctx.work, 'submit', track_submission)
    with TestClient(app, base_url='http://127.0.0.1:8123') as web, ThreadPoolExecutor(1) as pool:
        try:
            assert entered.wait(5)
            page = web.get('/setup?tab=import&source=spotify-library')
            token = re.search(r'name="selection_token" value="([^"]+)"', page.text)[1]
            resume = pool.submit(web.post, '/import/spotify-library/start', data={
                'selection_token': token, 'identity_id': identity, 'include_albums': 'on'})
            assert resume_queued.wait(5)
            assert not resume.done()
            later = ctx.work.submit(store.settings.set_setting, 'last_sync_at', '1000')
        finally:
            release.set()
        assert resume.result(timeout=5).status_code == 200
        later.result(timeout=5)
        assert float(store.settings.get_setting('last_sync_at')) == 1000
        assert _wait_for_library_job(web)['status'] == 'done'
        assert remote.album_ratings == [('OLAK-One', 'LIKE')]
