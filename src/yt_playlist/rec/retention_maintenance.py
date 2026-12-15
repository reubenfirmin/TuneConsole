"""Serial retention slices with independent progress, failures and retry clocks."""
from dataclasses import dataclass
from contextlib import nullcontext

from yt_playlist.core.activity import WorkClosing
from yt_playlist.core.retry_schedule import RetrySchedule

RETRY_SECONDS = 5
IDLE_SECONDS = 300


@dataclass
class Progress(RetrySchedule):
    result: object = None
    pending: bool = False
    error: str | None = None
    base: float = RETRY_SECONDS
    cap: float = IDLE_SECONDS
    exponent_cap: int = 6


def _did_work(result):
    if isinstance(result, int) and not isinstance(result, bool):
        return result > 0
    if isinstance(result, dict):
        if 'reclaimed' in result or 'compacted' in result:
            return bool(
                result.get('reclaimed', 0) > 0
                or (result.get('wal') or {}).get('checkpointed', 0) > 0
                or (result.get('compacted') or {}).get('vacuumed')
            )
        return any(
            bool(value)
            for key, value in result.items()
            if key not in {
                'pending', 'published', 'skipped', 'before_bytes', 'after_bytes',
                'remaining', 'wal_bytes', 'busy', 'log',
            }
        )
    return False


class Retention:
    def __init__(self, store, now_fn, logger, *, execute, monotonic, worker_run=None):
        # Construction does no collection or file/database inspection.
        self.store, self.now_fn, self.logger = store, now_fn, logger
        self.execute, self.monotonic = execute, monotonic
        self.progress = {}
        self.worker_run = worker_run or (lambda job: nullcontext())
        self._last_run_worked = False

    def run(self):
        with self.worker_run('retention') as execution:
            self._last_run_worked = False
            try:
                return self._run()
            finally:
                if execution is not None:
                    has_errors = any(state.error for state in self.progress.values())
                    if has_errors:
                        execution.status = 'failed'
                    elif not self._last_run_worked:
                        execution.record = False

    def _run(self):
        from yt_playlist.rec import group_roots, measurement, vibe_accuracy

        now = self.now_fn()
        repository = self.store.retention
        accuracy = self.progress.setdefault('Vibe prediction accuracy', Progress())
        self._step('Vibe prediction accuracy', vibe_accuracy.prepare, self.store, accuracy.result,
                   pending=lambda result: result.pending)
        self._step('managed file lifecycle', repository.maintain_managed_files, now,
                   pending=lambda _result: getattr(repository, 'managed_pending', lambda: False)(),
                   contention=lambda: bool(getattr(getattr(repository, 'managed', None), 'contention_deferred', False)))
        self._step('prediction provenance retirement', repository.maintain_prediction_provenance, now,
                   pending=lambda _result: getattr(repository, 'provenance_pending', lambda: False)())
        self._step('musical profile file collection', repository.collect_musical_profiles, now,
                   pending=lambda _result: getattr(repository, 'profiles_pending', lambda: False)())
        self._step('embedding file collection', repository.collect_embeddings, now,
                   pending=lambda _result: getattr(repository, 'embeddings_pending', lambda: False)())
        self._step('runtime history retirement', repository.maintain_runtime_history, now,
                   pending=lambda result: bool(result and any(result.values())))
        if hasattr(repository, 'maintain_undo_history'):
            self._step('undo history retirement', repository.maintain_undo_history, now,
                       pending=lambda result: bool(result and result.get('pending')))
        self._step('derived history retirement', group_roots.maintain_retention, self.store,
                   pending=lambda result: bool(result and result['pending']))
        self._step('served evidence retention', measurement.maintain_storage, self.store, now,
                   progress=True, pending=lambda result: result['pending'])
        if hasattr(repository, 'reclaim_database_pages'):
            self._step('database page reclamation', repository.reclaim_database_pages,
                       pending=lambda result: bool(result and result['pending']))
        return min(state.retry_at for state in self.progress.values())

    def _step(self, name, target, *args, pending=None, contention=None, **kwargs):
        state = self.progress.setdefault(name, Progress())
        if self.monotonic() < state.retry_at:
            return
        try:
            result = self.execute(name, target, *args, **kwargs)
            more = bool(pending and pending(result))
        except WorkClosing:
            # Shutdown cancels the bundle, rather than becoming an owner retry.
            raise
        except Exception as exc:
            self._last_run_worked = True
            state.error = f'{type(exc).__name__}: {exc}'
            delay = state.failed(self.monotonic())
            state.pending = True
            self.logger.warning('%s failed; retrying in %ss', name, delay, exc_info=True)
        else:
            worked = _did_work(result)
            if worked:
                self._last_run_worked = True
            state.result, state.pending = result, more
            state.error = None
            if more and not worked and (
                (contention is not None and contention())
                or name == 'database page reclamation'
            ):
                state.deferred(self.monotonic(), base=30, cap=IDLE_SECONDS)
            else:
                state.succeeded(self.monotonic(), cooldown=RETRY_SECONDS if more else IDLE_SECONDS)
            self.logger.debug('%s: %s', name, result)
            return result
