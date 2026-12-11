"""Thread-safe store-attached cache slot for prepared personal scores."""
import threading

_CACHE_LOCK = threading.Lock()


def owner(store):
    return getattr(store, '_evidence_source', store)


def get(store):
    target = owner(store)
    with _CACHE_LOCK:
        return getattr(target, '_prepared_personal_scores', None)


def put(store, entry):
    target = owner(store)
    with _CACHE_LOCK:
        target._prepared_personal_scores = entry


def clear(store):
    put(store, None)
