"""The drain deadline includes waiting for the coordinator itself."""
import asyncio
from threading import Event, Lock
from types import SimpleNamespace

import pytest

from yt_playlist.core.activity import Activity
from yt_playlist.web.app_shutdown import drain_application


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

    worker = SimpleNamespace(shutdown=lambda: None, join=lambda timeout: True)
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
        else:
            await asyncio.sleep(.01)
            assert not task.done()
            release.set()
            await task
            assert maintenance.is_set()

    try:
        asyncio.run(check())
    finally:
        release.set()
        pending.result(2)
        work.coordinator.shutdown()
        assert work.coordinator.join(2)
