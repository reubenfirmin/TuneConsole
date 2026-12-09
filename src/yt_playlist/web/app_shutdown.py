"""Drain the application's admitted work during server shutdown."""
import asyncio
from yt_playlist.core.worker_coordinator import URGENT


async def drain_application(ctx, stop, worker_lifecycle, diagnostics, threads, *, timeout):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    remaining = lambda: max(0, deadline - loop.time())
    ctx.work.close_admission()
    if getattr(ctx, 'live_events', None) is not None:
        if getattr(ctx, 'bridge', None) is not None and hasattr(ctx.bridge, 'remove_listener'):
            ctx.bridge.remove_listener(ctx.live_events.bridge_changed)
        ctx.live_events.close()
    if getattr(ctx, 'custom_commands', None) is not None:
        await asyncio.to_thread(ctx.custom_commands.shutdown)
    await ctx.pending_restart.close()
    diagnostics.stop()
    with worker_lifecycle:
        stop.set()
        ctx.rec_worker.shutdown()
        ctx.enrich_worker.shutdown()
    def stop_maintenance():
        try:
            if (stop_radio := getattr(ctx.radio, 'stop_workers', None)) is not None:
                stop_radio()
        finally:
            # Cancel disposable turns before this urgent command releases the
            # coordinator. Otherwise a queued worker can start in the gap
            # between the command completing and this coroutine resuming.
            ctx.work.coordinator.shutdown()

    # The deadline starts BEFORE admission to the writer. Waiting via call()
    # here used to strand an executor thread indefinitely behind a blocked
    # rating, before either of the later timed drain checks could even begin.
    try:
        maintenance = ctx.work.coordinator.submit(stop_maintenance,
            name='stop application maintenance', priority=URGENT)
    except RuntimeError:
        if not ctx.work.coordinator.stopping:
            raise
        stop_maintenance()
    else:
        try:
            await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(maintenance)), remaining())
        except TimeoutError:
            raise RuntimeError(f"Application shutdown timed out: {ctx.work.active}") from None
    drained = await asyncio.to_thread(ctx.work.wait, remaining())
    joined = await asyncio.to_thread(ctx.work.coordinator.join, remaining())
    for thread in threads:
        await asyncio.to_thread(thread.join, remaining())
    await asyncio.to_thread(ctx.rec_worker.join, remaining())
    await asyncio.to_thread(ctx.enrich_worker.join, remaining())
    if not drained or not joined or any(thread.is_alive() for thread in threads):
        raise RuntimeError(f"Application shutdown timed out: {ctx.work.active}")
    if (executions := getattr(ctx.work, 'executions', None)) is not None:
        await asyncio.to_thread(executions.observe, force=True)
    if ctx.updater is not None:
        await ctx.updater.close()
