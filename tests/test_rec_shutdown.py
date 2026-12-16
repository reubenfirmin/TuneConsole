"""Quit interrupts disposable calculations without abandoning admitted mutations."""
import logging
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from yt_playlist.core.activity import Activity, WorkClosing
from yt_playlist.core.db_context import RequestRead
from yt_playlist.composition import model_composition
from yt_playlist.rec import embedding_training as embed, ppr
from yt_playlist.rec.rec_worker import RecWorker


# Deliberately unbounded for the test's lifetime; the progress callback must stop it.
SLOW_SQL = """
WITH RECURSIVE slow(n) AS (
    VALUES(query_started()) UNION ALL SELECT n+1 FROM slow WHERE n<1000000000
)
SELECT sum(n) FROM slow
"""


@pytest.mark.parametrize("stop_worker", [False, True])
@pytest.mark.parametrize("operation", ["first-play", "content-snapshot"])
def test_quit_interrupts_rollup_sql_rolls_back_and_releases_waiting_request(
        file_backed_store, monkeypatch, caplog, stop_worker, operation):
    store = file_backed_store
    work = Activity()
    caplog.set_level(logging.INFO, logger=__name__)
    worker = RecWorker(SimpleNamespace(store=store, work=work,
        logger=logging.getLogger(__name__), now_fn=lambda: 1))
    store.accounts.upsert_account('Listener',None,True)
    store.history.record_history_plays(1,86400,['saved'],source_timezone='UTC')
    entered, request_waiting = threading.Event(), threading.Event()

    def slow_query():
        # Worker calculations own an independent reader. Register the probe on
        # that connection, rather than the foreground writer used by the test.
        store.conn.create_function("query_started", 0, lambda: (entered.set(), 0)[1])
        return store.conn.execute(SLOW_SQL).fetchone()

    # Keep the normal track read available to the waiting request after the
    # expensive artist calculation is cancelled.
    if operation == "first-play":
        original = store.trends.repository.first_play_map

        def first_plays(kind):
            if kind == "artist":
                return slow_query()
            return original(kind)

        monkeypatch.setattr(store.trends.repository, "first_play_map", first_plays)
        calculate = lambda: store.trends.first_play_map("artist")
    else:
        monkeypatch.setattr(store.rec_model, "get_rec_content_vectors", slow_query)
        calculate = store.rec_model.content_generation
    monkeypatch.setattr(worker, "_rebuild",
                        lambda: worker._stage("database calculation", calculate))

    def waiting_request():
        request_waiting.set()
        with RequestRead(store).entered():
            return store.trends.first_play_map("track")

    with ThreadPoolExecutor(1) as requests:
        worker._schedule(full=True)
        try:
            assert entered.wait(5)
            response = requests.submit(waiting_request)
            assert request_waiting.wait(5)
            assert response.result(3) == {"saved": 1}
            if stop_worker:
                worker.shutdown()
            else:
                # First Ctrl-C closes admission before Uvicorn begins lifespan cleanup.
                work.close_admission()
            assert worker.work.wait(3)
            worker.finish_shutdown()
            assert response.result(3) == {"saved": 1}
            assert work.wait(0) and not worker.busy
            assert not store.conn.in_transaction
            assert "rec worker rebuild failed" not in caplog.text
            assert "rec worker stopped for shutdown" in caplog.text
        finally:
            # Keep a broken regression from leaving test-owned threads alive.
            work.close_admission()
            worker.shutdown()
            store.conn.interrupt()
            assert worker.work.wait(5)
            worker.finish_shutdown()


def test_cancelled_rebuild_does_not_continue_after_best_effort_stage(store, monkeypatch):
    from yt_playlist.controllers.model_preparation import ModelPreparation
    from yt_playlist.composition import pool_composition

    work = Activity()
    worker = RecWorker(SimpleNamespace(store=store, work=work,
        logger=logging.getLogger(__name__), now_fn=lambda: 1))
    monkeypatch.setattr(ModelPreparation, "rebuild", lambda *args, **kwargs: {})

    def cancel(*args, **kwargs):
        work.close_admission()
        raise WorkClosing("stopped")

    monkeypatch.setattr(pool_composition, "scheduled", cancel)

    def unexpected(*args, **kwargs):
        pytest.fail("A cancelled rebuild started another stage")

    monkeypatch.setattr(worker.tasks, "home", unexpected)
    with pytest.raises(WorkClosing):
        worker.rebuild()
    assert work.wait(0) and not worker.busy


def test_shutdown_sql_cancellation_does_not_interrupt_an_admitted_mutation(store):
    work = Activity()
    release = work.admit("save playlist")
    try:
        with work.entered(release):
            work.close_admission()
            # Long enough to invoke the same SQLite progress handler many times.
            total = store.conn.execute("WITH RECURSIVE numbers(n) AS (VALUES(0) UNION ALL "
                "SELECT n+1 FROM numbers WHERE n<10000) SELECT sum(n) FROM numbers").fetchone()[0]
            store.settings.set_setting("saved-after-quit", str(total))
            # Owner reads use a bounded snapshot. That bound must not cancel
            # bookkeeping for the mutation already being drained.
            assert store.discovery.get_discovered_artists() == []
    finally:
        release()
    assert store.settings.get_setting("saved-after-quit") == "50005000"
    assert work.wait(0)


def test_ppr_stops_between_iterations():
    work = Activity()

    class Transition:
        shape = (3, 3)
        calls = 0

        def __matmul__(self, vector):
            self.calls += 1
            work.close_admission()
            return vector

    transition = Transition()
    with pytest.raises(WorkClosing):
        work.wrap("recommendation rebuild", ppr.ppr_rank, transition, [0], iters=500)()
    assert transition.calls == 1
    assert work.wait(0)


def test_cancelled_embedding_keeps_saved_vectors(store, monkeypatch):
    from tests.conftest import seed_catalog_track
    seed_catalog_track(store, 'old', 'Old song', 'Artist', video_id='old-video')
    seed_catalog_track(store, 'new', 'New song', 'Artist', video_id='new-video')
    store.rec_model.replace_rec_vectors([("old", np.ones(8, dtype=np.float32).tobytes())])
    work = Activity()

    def finish_after_quit(*args, **kwargs):
        work.close_admission()
        return ["new"], np.ones((1, 8), dtype=np.float32)

    monkeypatch.setattr(embed, "build_vectors_from_baskets", finish_after_quit)
    with pytest.raises(WorkClosing):
        work.wrap("recommendation rebuild", model_composition.preparation(store).rebuild, 8)()
    assert [key for key, _ in store.rec_model.get_rec_vectors()] == ["old"]


def test_quit_exits_process_with_sql_holding_database_and_urgent_command_waiting(
        tmp_path, request, _pristine_current_schema):
    from contextlib import closing
    from yt_playlist.core import sqlite as sqlite3

    database = tmp_path / "shutdown.db"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute('PRAGMA synchronous=OFF')
        _pristine_current_schema.backup(connection)
    initialized = tmp_path / "initialized"
    ready, output = tmp_path / "ready", tmp_path / "child.log"
    # A separate process exercises Python's executor shutdown too. A thread-only
    # server test misses the hang after Uvicorn logs "Finished server process".
    code = '''
import asyncio
import faulthandler
import logging
from yt_playlist.core import sqlite as sqlite3
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
import uvicorn
from starlette.applications import Starlette
from yt_playlist.__main__ import AppServer
from yt_playlist.core.activity import Activity
from yt_playlist.composition.store import Store
from yt_playlist.core.update_lifecycle import PendingRestart
from yt_playlist.core.work_diagnostics import CpuDiagnostics
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.web.app_lifecycle import drain_application

logging.basicConfig(level=logging.INFO)
faulthandler.dump_traceback_later(45, repeat=True)
store = Store(Path(sys.argv[4]))
store._bind_repositories()
store.conn.execute("PRAGMA journal_mode=WAL")
# The process owns the real application drain, signal handling, recommendation
# worker, and request executor. Routes and idle workers are absent here.
work = Activity()
logger = logging.getLogger(__name__)
ctx = SimpleNamespace(store=store, work=work, now_fn=time.time, logger=logger,
    radio=SimpleNamespace(stop_workers=lambda: None), updater=None,
    pending_restart=PendingRestart(work, None, (), None, logger, None),
    enrich_worker=SimpleNamespace(shutdown=lambda: None))
worker = ctx.rec_worker = RecWorker(ctx, enabled=False)
stop, worker_lifecycle = threading.Event(), threading.Lock()

@asynccontextmanager
async def lifespan(_app):
    work.open()
    work.coordinator.start()
    try:
        yield
    finally:
        await drain_application(ctx, stop, worker_lifecycle, CpuDiagnostics(work), (), timeout=30)

app = Starlette(lifespan=lifespan)
app.state.ctx = ctx
print("Loaded Store:", sys.modules[Store.__module__].__file__, flush=True)
print("Loaded AppServer:", sys.modules[AppServer.__module__].__file__, flush=True)
print("Loaded drain:", sys.modules[drain_application.__module__].__file__, flush=True)
print("Runtime:", sys.executable, sys.version, "SQLite", sqlite3.sqlite_version, flush=True)
worker.enabled = True
# This case owns a rebuild interrupted by Quit. Run its controlled rebuild
# without consuming unrelated pending catalog preparation first.
worker._prepare_content = lambda: False
entered = threading.Event()
def query():
    store.conn.create_function("query_started", 0, lambda: (entered.set(), 0)[1])
    store.conn.execute(sys.argv[2]).fetchone()
worker._rebuild = lambda: worker._stage("trend rollups", query)

class Server(AppServer):
    async def startup(self, sockets=None):
        self.exiting = asyncio.Event()
        await super().startup(sockets)
        Path(sys.argv[3]).write_text("initialized")
        # Start the contention exercise only after the parent acknowledges that
        # real schema/app initialization has completed within its separate bound.
        assert await asyncio.to_thread(sys.stdin.readline) == "start\\n"
        faulthandler.dump_traceback_later(5, repeat=True)
        worker._schedule(full=True)
        assert await asyncio.to_thread(entered.wait, 5)
        # The foreground writer must remain usable while the disposable reader
        # is busy. Quit must then cancel that reader and finish the process.
        def waiting_request():
            store.settings.set_setting("queued", "saved during shutdown")
        pending = work.submit(waiting_request)
        await asyncio.wait_for(asyncio.wrap_future(pending), 3)
        faulthandler.cancel_dump_traceback_later()
        Path(sys.argv[1]).write_text("ready")

    async def main_loop(self):
        # Wake on the actual signal instead of waiting for the idle poll.
        await self.exiting.wait()

    def handle_exit(self, sig, frame):
        super().handle_exit(sig, frame)
        asyncio.get_running_loop().call_soon_threadsafe(self.exiting.set)

Server(uvicorn.Config(app, host="127.0.0.1", port=0, loop="asyncio", http="h11", ws="none",
    timeout_graceful_shutdown=0.1, log_config=None)).run()
'''
    with output.open("w") as logs:
        child = subprocess.Popen([sys.executable, "-c", code, str(ready), SLOW_SQL,
                                  str(initialized), str(database)],
                                 stdin=subprocess.PIPE, text=True,
                                 stdout=logs, stderr=subprocess.STDOUT,
                                 cwd=Path(__file__).resolve().parents[1])
        try:
            # App initialization has its own bound. The shutdown deadline
            # starts after both the SQL owner and waiting request are live.
            deadline = time.monotonic() + 60
            while not initialized.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(.005)
            assert initialized.exists(), output.read_text()
            child.stdin.write("start\n")
            child.stdin.flush()
            deadline = time.monotonic() + 10
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(.005)
            assert ready.exists(), output.read_text()
            child.send_signal(signal.SIGINT)
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pytest.fail(output.read_text())
            assert child.returncode in (0, -signal.SIGINT), output.read_text()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            child.stdin.close()
    logged = output.read_text()
    request.node.user_properties.append(("child_log", logged))
    assert "rec worker stopped for shutdown" in logged
    assert "Application shutdown complete" in logged
    assert "did not stop" not in logged
    assert "Application shutdown failed" not in logged
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as reader:
        assert reader.execute("SELECT value FROM settings WHERE key='queued'").fetchone()[0] == 'saved during shutdown'
