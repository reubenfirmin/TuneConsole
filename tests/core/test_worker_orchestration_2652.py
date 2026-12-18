"""Regression tests for #2652 worker orchestration, job lifecycle, and ledger/audit cleanup."""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from yt_playlist.controllers import worker_audit
from yt_playlist.controllers.history_imports import HistoryImports
from yt_playlist.controllers.managed_file_retention import ManagedFileRetention
from yt_playlist.controllers.road_trip_drafts import RoadTripDrafts
from yt_playlist.controllers.worker_executions import WorkerExecutions
from yt_playlist.core.activity import Activity, WorkClosing
from yt_playlist.core.worker_ledger import WorkerLedger
from yt_playlist.rec.worker_dispatch import PendingDispatch
from yt_playlist.rec.worker_queue import Job, PendingJobs
from yt_playlist.web.jobs import SyncJobs, start_library_pool
from yt_playlist.web.routes.enrich import EnrichHandlers


def test_library_pool_and_history_import_run_finish_job_on_launch_failure(tmp_path):
    jobs = SyncJobs()
    work = Activity()
    work.close_admission('shutdown')
    ctx = SimpleNamespace(
        jobs=jobs,
        work=work,
        logger=SimpleNamespace(warning=lambda *a, **kw: None),
    )

    with pytest.raises(WorkClosing):
        start_library_pool(ctx, {'genre': 'jazz'}, exclude_keys=[])
    assert not jobs.has_active()
    job = next(iter(jobs._jobs.values()))
    assert job.done is True
    assert job.outcome == 'failed'

    # HistoryImports.run cleans up both WorkClosing and unexpected startup errors.
    broken_work = SimpleNamespace(start_worker=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('boom')))
    importer = HistoryImports(
        jobs=jobs,
        work=broken_work,
        settings=SimpleNamespace(),
        history=SimpleNamespace(),
        importers={},
        seed_spotify=lambda *a, **kw: None,
        seed_takeout=lambda *a, **kw: None,
        resolve_spotify=lambda *a, **kw: None,
        now=lambda: 100.0,
    )
    with pytest.raises(RuntimeError, match='boom'):
        asyncio.run(importer.run('spotify', b'{}'))
    assert not jobs.has_active()
    latest = jobs.latest('history_import', {'source': 'spotify'})
    assert latest is not None and latest.done is True and latest.outcome == 'failed'


def test_enrich_handlers_routes_lookup_genre_through_ctx_enrichment_commands(store, monkeypatch):
    from yt_playlist.web.context import Ctx

    launched = []
    ctx = Ctx(
        store=store,
        client_provider=lambda: {},
        now_fn=lambda: 1000.0,
        templates=SimpleNamespace(),
        jobs=SyncJobs(),
    )
    ctx.start_enrichment_worker = lambda target: (launched.append(target), SimpleNamespace())[1]
    ctx.store.tracks.upsert_track(
        video_id='vid-2652',
        title='Song',
        artist='Artist',
        available=True,
        created_at=900.0,
    )
    tid = store.conn.execute("SELECT id FROM catalog_tracks WHERE video_id='vid-2652'").fetchone()[0]

    handlers = EnrichHandlers(ctx)
    job = handlers.commands.lookup_genre(store, tid)
    assert job is not None
    assert len(launched) == 1


def test_road_trip_launch_admits_single_activity_token():
    work = Activity()
    admitted = []
    orig_admit = work.admit

    def spy_admit(name):
        admitted.append(name)
        return orig_admit(name)

    work.admit = spy_admit
    drafts = RoadTripDrafts(
        repository=SimpleNamespace(),
        transitions=SimpleNamespace(),
        acquisition=SimpleNamespace(),
        now=lambda: 100.0,
        work=work,
        spawn=work.start_worker,
        artist_genre=lambda *_a: None,
        served=lambda *_a: None,
        identity=lambda *_a: None,
        draft_recordings=lambda keys: {},
        record=lambda *_a: None,
    )
    job = SimpleNamespace(recipe_id=1, revision='r1', done=False)
    drafts._run = lambda _job: None
    drafts._launch(job)
    assert work.wait(5) is True
    assert admitted == ['road_trip']


def test_pending_dispatch_uses_central_retry_policies(monkeypatch):
    pending = PendingJobs()
    calls = []
    clock = [100.0]

    class Commands:
        def taste(self):
            raise RuntimeError('taste')

        def retention(self):
            raise RuntimeError('retention')

        def home(self):
            raise RuntimeError('home')

        def poll_tv(self):
            pass

        def choices(self):
            raise RuntimeError('choices')

        def tv(self):
            raise RuntimeError('tv')

    dispatch = PendingDispatch(
        pending.retry,
        Commands(),
        lock=threading.RLock(),
        checkpoint=lambda: None,
        schedule=lambda **_kw: None,
        clock=lambda: clock[0],
        logger=SimpleNamespace(warning=lambda *a, **kw: None),
        execute=lambda job, target, *a, **kw: (calls.append(job), target(*a, **kw))[1],
    )
    steps = dispatch.steps({
        Job.RETENTION: True,
        Job.HOME: True,
        Job.CHOICES: True,
        Job.TV: True,
    })
    list(steps)
    assert pending.retry[Job.RETENTION].retry_at == pytest.approx(105.0)
    assert pending.retry[Job.HOME].retry_at == pytest.approx(160.0)
    assert pending.retry[Job.CHOICES].retry_at == pytest.approx(160.0)
    assert pending.retry[Job.TV].retry_at == pytest.approx(160.0)


def test_home_generation_does_not_record_unregistered_job_in_ledger(store, tmp_path):
    from yt_playlist.web.context import Ctx
    from yt_playlist.web.routes.home_generation import build as build_home_gen
    from tests.template_support import web_templates
    from starlette.testclient import TestClient
    from fastapi import FastAPI

    work = Activity()
    ledger = WorkerLedger(tmp_path / 'workers')
    work.executions = WorkerExecutions(ledger)
    work.coordinator.writer = store
    ctx = Ctx(
        store=store,
        client_provider=lambda: {},
        now_fn=lambda: 1000.0,
        templates=web_templates(),
        jobs=SyncJobs(),
        work=work,
    )
    app = FastAPI()
    app.include_router(build_home_gen(ctx))
    with TestClient(app) as client:
        resp = client.post('/home/generate', data={'name': 'Empty Mix', 'tracks': '[]'})
        assert resp.status_code == 200
    assert [row['job'] for row in ledger.records()] == []


def test_managed_retention_helpers_and_worker_audit_registry(tmp_path):
    retention = ManagedFileRetention(
        SimpleNamespace(conn=None),
        SimpleNamespace(),
        contracts=(),
        pending_roots=(),
    )
    assert retention._budget_exhausted(0.0) is True
    assert retention.pending is True

    # Missing path -> deleted=False, drop_receipt=True
    assert retention._remove_aged_receipt(tmp_path / 'missing.json', 100.0) == (False, True)
    assert set(worker_audit.RECOMMENDATION_JOBS) == set(Job)
    assert set(worker_audit.PURPOSE_SUMMARIES) == (
        {j.value for j in Job}
        | {row[0] for row in worker_audit.OTHER_JOBS}
        | {row[0] for row in worker_audit.ON_DEMAND_JOBS}
    )
