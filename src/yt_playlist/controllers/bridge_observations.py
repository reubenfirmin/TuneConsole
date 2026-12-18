"""Schedule local observations without stopping the transport's response pump."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Lock


class BridgeObservations:
    def __init__(self, work, *, observe, connected, logger, selection):
        self.work, self.observe = work, observe
        self.selection = selection
        self.connected, self.logger = connected, logger
        self._pending, self._lock = set(), Lock()
        self._history = None

    def _submit(self, executor, target, *args):
        future = executor.submit(target, *args)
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
        return self.submit_independent(self.connected)

    def submit_independent(self, target, *args):
        """Drain background work on disconnect without delaying ordered history."""
        return self._submit(self.work, target, *args)

    def retire(self):
        """Finish admitted observations without changing application playback."""
        if self._history is not None:
            self._history.shutdown()
            self._history = None
        self.drain()

    def receive(self, kind, body, now):
        report = deepcopy(body)
        if kind == 'live':
            report['_selection'] = self.selection()
        # One writer preserves wire order even when a socket replaces another.
        # The socket lifecycle excludes new frames during final retirement.
        if self._history is None:
            self._history = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bridge-history')
        return self._submit(self._history, self.observe, kind, report, now)
