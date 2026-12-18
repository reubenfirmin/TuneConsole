"""Cancelled request awaiters cannot abandon album report work."""
import asyncio
import threading

from fastapi.testclient import TestClient
import httpx
import pytest

from tests.test_spotify_album_import import AlbumClient, album_zip
from tests.home_fixture_support import without_metadata_providers
from tests.store_fixture_support import _file_consumer_store, bounded_consumer_schema, without_query_timing
from tests.web_consumer_support import install_routes
from tests.web.test_spotify_data_route import _select_library
from yt_playlist.composition.spotify_transfer_composition import commands
from yt_playlist.library.spotify_library import import_spotify_library, SPOTIFY_REPORT_SCHEMA
from yt_playlist.web.app import create_app
from tests.spotify_import_support import JOB_KEY, load_job, save_job


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture(scope='module')
def report_schema():
    with bounded_consumer_schema(()) as schema:
        yield schema


@pytest.fixture
def store(tmp_path, report_schema):
    # Retain real guards, independent readers and instrumented admission across
    # the cancelled awaiter and its still-running publication worker.
    with _file_consumer_store(tmp_path, report_schema) as database:
        yield database


@pytest.fixture(autouse=True)
def report_routes(monkeypatch, without_metadata_providers):
    install_routes(monkeypatch, 'setup')
    # This owner checks cancellation and publication after a terminal provider
    # result. Retry backoff is a lower collaborator with independent coverage.
    monkeypatch.setattr('yt_playlist.controllers.spotify_library.with_retry', lambda operation: operation())



@pytest.mark.parametrize("failed", [False, True], ids=["success", "provider-failure"])
def test_cancelled_request_keeps_import_worker_until_publication(store, failed):
    iid = store.accounts.upsert_account("Main", None, True)
    entered, release = threading.Event(), threading.Event()

    class HeldClient(AlbumClient):
        def rate_playlist(self, playlist_id, rating):
            entered.set()
            assert release.wait(5)
            if failed:
                raise RuntimeError("Controlled provider failure after cancellation")
            return super().rate_playlist(playlist_id, rating)

    remote = HeldClient()
    app = create_app(store, lambda: {iid: remote}, now_fn=lambda: 1000, background_work=False)
    ctx = app.state.ctx
    with TestClient(app, base_url='http://127.0.0.1:8123') as selecting:
        token, _ = _select_library(selecting, album_zip("One"))

        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                        base_url="http://127.0.0.1:8123") as web:
                request = asyncio.create_task(web.post("/import/spotify-library/start", data={
                    "selection_token": token, "identity_id": iid, "include_albums": "on"}))
                try:
                    assert await asyncio.to_thread(entered.wait, 2)
                    # The request can already have returned: provider work belongs
                    # to its admitted worker in either case.
                    request.cancel()
                    try:
                        await request
                    except asyncio.CancelledError:
                        pass
                    assert commands(ctx).reports.running and ctx.work.active
                    assert (await web.post("/import/spotify-library/delete-report")).status_code == 409
                    ctx.work.close_admission()
                    assert not ctx.work.wait(.01)
                finally:
                    release.set()
                    assert await asyncio.to_thread(ctx.work.wait, 3)
                assert not commands(ctx).reports.running and not ctx.spotify_import_lock.locked()
                ctx.work.open()
                job = load_job(store)
                assert job["status"] == ("queued" if failed else "done")
                assert job["report"]["details"]["albums"][0]['reason'] == (
                    'lookup_or_save_failed' if failed else 'saved')
                assert remote.album_ratings == ([] if failed else [("OLAK-One", "LIKE")])
                assert (await web.post("/import/spotify-library/delete-report")).status_code == (409 if failed else 303)
        asyncio.run(run())
