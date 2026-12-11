"""Schedule local observations without stopping the transport's response pump."""
from copy import deepcopy
from threading import Lock


class BridgeObservations:
    def __init__(self, work, *, observe, connected, logger):
        self.work, self.observe = work, observe
        self.connected, self.logger = connected, logger
        self._pending, self._lock = set(), Lock()

    def _submit(self, target, *args):
        future = self.work.submit(target, *args)
        with self._lock:
            self._pending.add(future)
        def finished(result):
            try:
                result.result()
            except Exception:
                self.logger.warning('bridge observation failed', exc_info=True)
            finally:
                with self._lock:
                    self._pending.discard(result)
        future.add_done_callback(finished)
        return future

    def drain(self):
        with self._lock:
            pending = tuple(self._pending)
        for future in pending:
            try:
                future.result()
            except Exception:
                pass  # The completion callback owns diagnostics.

    def connection(self):
        return self._submit(self.connected)

    def retire(self):
        """Finish admitted observations without changing application playback."""
        self.drain()

    def receive(self, kind, body, now):
        # Publish before returning to the socket pump. Persistence is scheduled
        # by the journal; reception never queues behind a running worker.
        # Player observations are listening evidence and presentation only.
        # Preparation and playlist commands belong to explicit actions and
        # independent workers, never to this receive path.
        return self.observe(kind, deepcopy(body), now)
