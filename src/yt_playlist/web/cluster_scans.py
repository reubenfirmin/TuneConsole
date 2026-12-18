"""One managed, cancellable Clusters scan at a time per application."""
import asyncio
import threading

from yt_playlist.core.activity import cancellable_work, check_stopping
from yt_playlist.core.numerics import limit_native_threads
from yt_playlist.core.worker_coordinator import INTERACTIVE


class ClusterScans:
    def __init__(self, work, snapshot):
        self.work, self.snapshot = work, snapshot
        self.gate = asyncio.Semaphore(1)

    def preload(self, prepare):
        # The same interactive slot serializes page preparation with clicks.
        def load():
            limit_native_threads()
            with self.snapshot() as snapshot:
                prepare(snapshot.store)

        self.work.schedule('cluster preload', load, priority=INTERACTIVE)

    async def run(self, calculate, body, publish=None):
        # Wait without admitting another calculation or allocating its matrix.
        await self.gate.acquire()
        cancelled = threading.Event()
        try:
            # A click needs a request reader even while maintenance is running.
            task = asyncio.wrap_future(self.work.start_worker(self._scan,
                args=(calculate, body, publish, cancelled), worker='cluster_scan', priority=INTERACTIVE))
        except BaseException:
            self.gate.release()
            raise
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finally:
            # A cancelled HTTP request can leave its turn unwinding. Keep the
            # slot until that admitted work has actually released its reader.
            def finished(done):
                self.gate.release()
                if not done.cancelled():
                    done.exception()  # observe cancellation/shutdown exceptions
            task.add_done_callback(finished)

    def _scan(self, calculate, body, publish, cancelled):
        limit_native_threads()
        with cancellable_work(cancelled.is_set):
            with self.snapshot() as snapshot:
                payload, details = calculate(snapshot.store, body)
                check_stopping()
            if publish is not None:
                check_stopping()
                publish(payload, details, body)
            return payload
