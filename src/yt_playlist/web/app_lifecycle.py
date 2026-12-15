"""Start and drain background work for one application lifespan."""
import asyncio
from contextlib import asynccontextmanager
import logging
import threading

from yt_playlist.composition.command_composition import stop_custom_commands
from yt_playlist.core.db_reads import MAX_BACKGROUND_READERS
from yt_playlist.core.work_diagnostics import CpuDiagnostics
from yt_playlist.core.worker_coordinator import URGENT
from yt_playlist.providers import genres


@asynccontextmanager
async def application_lifespan(ctx, stop, *, preload_home, background_work, idle_monitor):
    logging.getLogger(__name__).info(
        'Foreground reads unbounded: background_max=%d '
        'radio_planning=detached live_radio_reader=checkpoint-only radio_rejoin=checkpoint',
        MAX_BACKGROUND_READERS)
    worker_lifecycle = threading.Lock()
    diagnostics = CpuDiagnostics(ctx.work)
    threads = []

    def start_background():
        with worker_lifecycle:
            if stop.is_set():
                return
            if ctx.bridge.connected:
                ctx.store.settings.set_setting('bridge_paired', '1')
                ctx.clear_all_auth_expired()
            if ctx.store.genres.catalog_needs_setup():
                genres.configure(ctx.store)
            ctx.radio.prepare()
            if not stop.is_set():
                ctx.rec_worker.start_ticker()
                ctx.enrich_worker.start_ticker()

    ctx.work.open()
    stop.clear()
    ctx.live_events.open()
    radio_listener = None
    if hasattr(ctx.bridge, 'add_listener'):
        ctx.bridge.add_listener(ctx.live_events.bridge_changed)

        def radio_listener(kind, _previous=None, current=None):
            if kind in ('observe', 'resume') and current and getattr(ctx, 'radio', None) is not None:
                playing = current[0] if isinstance(current, tuple) else current
                if isinstance(playing, dict) and getattr(ctx.bridge, 'connected', False):
                    ctx.radio.note_live_playback(playing)

        ctx.bridge.add_listener(radio_listener)
    ctx.work.coordinator.start()
    try:
        await asyncio.to_thread(preload_home)
        ctx.local_music.schedule_identification()
        if background_work:
            diagnostics.start()
            ctx.work.start_worker(start_background, name='background startup')
        ctx.background_jobs.start(full=background_work)
        if idle_monitor is not None:
            monitor = threading.Thread(target=idle_monitor, args=(stop,), daemon=True)
            monitor.start()
            threads.append(monitor)
        yield
    finally:
        if radio_listener is not None and hasattr(ctx.bridge, 'remove_listener'):
            ctx.bridge.remove_listener(radio_listener)
        try:
            await drain_application(ctx, stop, worker_lifecycle, diagnostics, threads, timeout=30)
        finally:
            ctx.local_music.stop_identification_retry()


async def drain_application(ctx, stop, worker_lifecycle, diagnostics, threads, *, timeout):
    ctx.work.close_admission()
    stop.set()
    deadline = asyncio.get_running_loop().time() + timeout
    try:
        async with asyncio.timeout_at(deadline):
            await _drain(ctx, worker_lifecycle, diagnostics, threads, deadline)
    except TimeoutError:
        raise RuntimeError(f"Application shutdown timed out: {ctx.work.active}") from None


async def _drain(ctx, worker_lifecycle, diagnostics, threads, deadline):
    def remaining():
        return max(0, deadline - asyncio.get_running_loop().time())

    def cancel_workers():
        with worker_lifecycle:
            ctx.rec_worker.shutdown()
            ctx.enrich_worker.shutdown()

    if getattr(ctx, 'live_events', None) is not None:
        if getattr(ctx, 'bridge', None) is not None and hasattr(ctx.bridge, 'remove_listener'):
            ctx.bridge.remove_listener(ctx.live_events.bridge_changed)
        ctx.live_events.close()
    if getattr(ctx, 'custom_commands', None) is not None:
        await asyncio.to_thread(stop_custom_commands, ctx)
    await ctx.pending_restart.close()
    diagnostics.stop()
    await asyncio.to_thread(cancel_workers)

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
        await asyncio.shield(asyncio.wrap_future(maintenance))
    drained = await asyncio.to_thread(ctx.work.wait, remaining())
    joined = await asyncio.to_thread(ctx.work.coordinator.join, remaining())
    for thread in threads:
        await asyncio.to_thread(thread.join, remaining())
    if not drained or not joined or any(thread.is_alive() for thread in threads):
        raise TimeoutError
    await asyncio.to_thread(ctx.rec_worker.finish_shutdown)
    if (executions := getattr(ctx.work, 'executions', None)) is not None:
        await asyncio.to_thread(executions.observe, force=True)
    if ctx.updater is not None:
        await ctx.updater.close()
