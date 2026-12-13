"""Retire expired mix menus and unreferenced recommendation files."""
import threading
import time

from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.core.group_admission import source, admission

BATCH_ROWS = 128


def retired(store, offers, checkpoints):
    """The ledger calls this after its protected records were removed."""
    for offset in range(0, len(offers), BATCH_ROWS):
        source(store).group_evidence.retire(offers[offset:offset + BATCH_ROWS])
    source(store).group_evidence.collect_mix_dictionary()


def maintain_retention(store):
    """Give each retirement domain its own bounded, resumable turn.

    This work does not pause activity recording or hold recovery intent open.
    Each collector has its own budget. Retirement and completed unlinks survive
    restarts.
    """
    store = source(store)
    result = dict(pending=False, output_files=0, output_bytes=0, checked_files=0)
    deadline = 0

    def exhausted():
        # Yield only after the owner has committed/advanced its prefix. The
        # elapsed-time boundary cannot interrupt SQL and roll that prefix back.
        if time.monotonic() >= deadline:
            result['pending'] = True
            return True
        return False

    def files():
        collector = getattr(store, '_recommendation_output_collector', None)
        if collector is None:
            collector = store._recommendation_output_collector = store.group_evidence.output_collector()
        while True:
            progress = store.group_evidence.collect_output_files(collector)
            for name, value in (('output_files', progress.files), ('output_bytes', progress.byte_size),
                                ('checked_files', progress.checked)):
                result[name] = result.get(name, 0) + value
            if progress.blocked:
                result['pending'] = True
                return
            if not progress.pending:
                delattr(store, '_recommendation_output_collector')
                return
            if exhausted():
                return

    turns = [(files, 1.0), (store.group_evidence.collect_unpublished_mixes, .25)]
    with store._lock:
        if not hasattr(store, '_retention_lock'):
            store._retention_lock = threading.Lock()
    if not store._retention_lock.acquire(blocking=False):
        result['pending'] = True
        return result
    try:
        for callback, seconds in turns:
            deadline = time.monotonic() + seconds
            try:
                callback()
            except WorkBudgetExceeded:
                result['pending'] = True
    finally:
        store._retention_lock.release()
    store._retention_progress = result
    return result


def close_retention(store):
    """Release any directory iterator after the worker has stopped."""
    collector = getattr(store, '_recommendation_output_collector', None)
    if collector is not None:
        collector.close()
        delattr(store, '_recommendation_output_collector')
