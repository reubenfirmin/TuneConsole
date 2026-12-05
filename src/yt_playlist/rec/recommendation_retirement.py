"""Retire obsolete recommendations before admitting another live preparation round."""
import logging
import threading
import time

from yt_playlist.core.activity import WorkBudgetExceeded, check_cancellable_work
from yt_playlist.core.group_admission import source

log = logging.getLogger(__name__)


def drain(store, now):
    """Occupy the worker, never the database lock, for the complete eligible backlog.

    Existing collectors preserve live roots and commit small durable prefixes.
    Read-only app admission pauses new mutations, not SQL reads or reader pins.
    A failure leaves recovery pending; the worker retries before other jobs.
    """
    store = source(store)
    with store._lock:
        if not hasattr(store, '_recommendation_retirement_lock'):
            store._recommendation_retirement_lock = threading.Lock()
    if not store._recommendation_retirement_lock.acquire(blocking=False):
        raise WorkBudgetExceeded('Recommendation cleanup is already running')
    started = time.monotonic()
    progress = dict(generations=0, pools=0, rows=0)
    try:
        if not store.recommendations.retirement_pending():
            store._recommendation_retirement_pending = False
            return
        store._recommendation_retirement_pending = True
        store._recommendation_retirement_progress = progress
        store._recommendation_retirement_error = ''
        checkpoint_at = started + 1
        while True:
            check_cancellable_work()
            generation = store.recommendations.cleanup_generations(checkpoint=False)
            pool = store.recommendations.cleanup_pools(checkpoint=False)
            for result in (generation, pool):
                progress['generations'] += result.generations
                progress['pools'] += result.pools
                progress['rows'] += result.rows
            if time.monotonic() >= checkpoint_at:
                store.recommendations.checkpoint_retirement()
                checkpoint_at = time.monotonic() + 1
                log.info('Recommendation cleanup progress: %s', progress)
            if not generation and not pool:
                break
        if store.recommendations.retirement_pending():
            raise WorkBudgetExceeded('Recommendation cleanup has more eligible work')
        store._recommendation_retirement_pending = False
        log.info('Recommendation cleanup complete: elapsed=%.3fs %s', time.monotonic() - started, progress)
        return dict(progress)
    except BaseException as error:
        store._recommendation_retirement_pending = True
        store._recommendation_retirement_error = type(error).__name__
        raise
    finally:
        try:
            if progress['rows'] or progress['pools'] or progress['generations']:
                store.recommendations.checkpoint_retirement()
        finally:
            store._recommendation_retirement_lock.release()
