"""The drain deadline includes waiting for the coordinator itself."""
import asyncio
from threading import Event, Lock
from types import SimpleNamespace

import pytest

from yt_playlist.core.activity import Activity
from yt_playlist.web.app_lifecycle import drain_application


@pytest.mark.parametrize('expire', [False, True])
def test_shutdown_budget_covers_first_queued_maintenance_turn(expire):
    work = Activity()
    entered, release, maintenance = Event(), Event(), Event()

    def held():
        entered.set()
        assert release.wait(5)

    pending = work.submit(held)
    assert entered.wait(2)

    async def close():
        pass

    finished = []
    worker = SimpleNamespace(shutdown=lambda: None,
        finish_shutdown=lambda: finished.append((maintenance.is_set(), work.active, work.coordinator.join(0))))
    ctx = SimpleNamespace(work=work, pending_restart=SimpleNamespace(close=close),
        radio=SimpleNamespace(stop_workers=maintenance.set), rec_worker=worker,
        enrich_worker=worker, updater=None)

    async def check():
        task = asyncio.create_task(drain_application(ctx, Event(), Lock(),
            SimpleNamespace(stop=lambda: None), (), timeout=.05 if expire else 2))
        if expire:
            with pytest.raises(RuntimeError, match='shutdown timed out'):
                await asyncio.wait_for(task, .5)
            assert not maintenance.is_set() and not pending.done()
            assert not finished
        else:
            await asyncio.sleep(.01)
            assert not task.done()
            release.set()
            await task
            assert maintenance.is_set()
            assert finished == [(True, (), True)]

    try:
        asyncio.run(check())
    finally:
        release.set()
        pending.result(2)
        work.coordinator.shutdown()
        assert work.coordinator.join(2)


def test_drain_application_handles_already_stopping_coordinator():
    work = Activity()
    maintenance = Event()
    work.coordinator.shutdown()

    async def close():
        pass

    worker = SimpleNamespace(shutdown=lambda: None, finish_shutdown=lambda: None)
    ctx = SimpleNamespace(work=work, pending_restart=SimpleNamespace(close=close),
        radio=SimpleNamespace(stop_workers=maintenance.set), rec_worker=worker,
        enrich_worker=worker, updater=None)

    asyncio.run(drain_application(ctx, Event(), Lock(),
        SimpleNamespace(stop=lambda: None), (), timeout=2))
    assert maintenance.is_set()
    assert work.coordinator.join(2)


def test_drain_created_clients_preserves_active_lifespan_clients(store):
    from fastapi.testclient import TestClient
    from tests.web_support import account_client, drain_created_clients
    from yt_playlist.web.app import create_app

    unmanaged, _, _ = account_client(store, background_work=False)
    managed, _, _ = account_client(store, background_work=False)
    direct_unmanaged = TestClient(create_app(store, dict, background_work=False))
    direct_managed = TestClient(create_app(store, dict, background_work=False))
    with managed, direct_managed:
        drain_created_clients()
        assert unmanaged.app.state.ctx.work.coordinator.stopping is True
        assert direct_unmanaged.app.state.ctx.work.coordinator.stopping is True
        assert managed.app.state.ctx.work.coordinator.stopping is False
        assert direct_managed.app.state.ctx.work.coordinator.stopping is False
    assert managed.app.state.ctx.work.coordinator.stopping is True
    assert direct_managed.app.state.ctx.work.coordinator.stopping is True
