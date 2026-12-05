"""The import lock belongs to the scheduled worker until its final publication."""
import threading

from fastapi.testclient import TestClient
import pytest

from tests.test_spotify_album_import import AlbumClient, album_zip
from tests.web.test_spotify_data_route import _import_library, _select_library, _wait_for_library_job
from yt_playlist.web.app import create_app
from yt_playlist.library.spotify_transfer_composition import commands
from yt_playlist.web.spotify_import import current_job


@pytest.mark.parametrize("phase", ["prepare_spotify_library", "import_spotify_library"])
def test_worker_failure_is_recorded_and_releases_owner(store, monkeypatch, phase):
    iid = store.accounts.upsert_account("Main", None, True)
    app = create_app(store, lambda: {iid: AlbumClient()}, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1:8123') as web:
        token, _ = _select_library(web, album_zip("One"))
        def fail(*args, **kwargs):
            raise RuntimeError("Controlled provider failure")
        monkeypatch.setattr('yt_playlist.controllers.spotify_library.' + phase, fail)
        assert web.post("/import/spotify-library/start", data={
            "selection_token": token, "identity_id": iid, "include_albums": "on"}).status_code == 200
        assert _wait_for_library_job(web)["status"] == "error"
        records = [run for run in app.state.ctx.work.executions.records() if run["job"] == "spotify_transfer"]
        assert records[-1]["status"] == "failed"
        assert not app.state.ctx.spotify_import_lock.locked()


@pytest.mark.parametrize("failure", ["persistence", "thread-create", "thread-start"])
def test_failed_scheduling_releases_lock_and_retry_succeeds(store, monkeypatch, failure):
    iid = store.accounts.upsert_account("Main", None, True)
    app = create_app(store, lambda: {iid: AlbumClient()}, now_fn=lambda: 1000, background_work=False)
    with TestClient(app, base_url='http://127.0.0.1:8123') as web:
        ctx = app.state.ctx
        token, _ = _select_library(web, album_zip("One"))
        def fail(*args, **kwargs):
            raise RuntimeError("Controlled scheduling failure")
        with monkeypatch.context() as broken:
            if failure == "persistence":
                broken.setattr(commands(ctx).reports, "save", fail)
            elif failure == "thread-create":
                construct = threading.Thread
                def constructor(*args, **kwargs):
                    if kwargs.get("name") == "spotify-library-import":
                        fail()
                    return construct(*args, **kwargs)
                broken.setattr(threading, "Thread", constructor)
            else:
                start = threading.Thread.start
                def thread_start(thread):
                    if thread.name == "spotify-library-import":
                        fail()
                    return start(thread)
                broken.setattr(threading.Thread, "start", thread_start)
            with pytest.raises(RuntimeError, match="Controlled scheduling failure"):
                web.post("/import/spotify-library/start", data={
                    "selection_token": token, "identity_id": iid, "include_albums": "on"})
        assert not ctx.spotify_import_lock.locked()
        assert ctx.work.wait(.5)
        if failure != "persistence":
            assert current_job(ctx)["status"] == "error"
        # A fresh selection can retry; album receipts survive report replacement.
        job = _import_library(web, store, iid, payload=album_zip("One"), indices=())
        assert job["report"]["albums_imported"] == 1
        records = [run for run in ctx.work.executions.records() if run["job"] == "spotify_transfer"]
        assert records[-1]["status"] == "completed"
