"""Acquire optional related-artist evidence outside model snapshots."""
from collections import OrderedDict
import logging
import threading
import time
import weakref

from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing, check_stopping
from yt_playlist.rec import artist_model

logger = logging.getLogger(__name__)

_CACHE_TTL_SECONDS = 1800.0
_CACHE_MAX_ENTRIES = 512
_CACHE_LOCK = threading.Lock()
_CACHE: weakref.WeakKeyDictionary[object, OrderedDict[str, tuple[float, list]]] = weakref.WeakKeyDictionary()


def youtube(client, reference):
    if client is None or reference is None:
        return []
    if not (browse := reference['provider_ids'].get('youtube')):
        return []
    now = time.monotonic()
    with _CACHE_LOCK:
        try:
            client_cache = _CACHE.get(client)
        except TypeError:
            client_cache = None
        if client_cache is not None:
            cached = client_cache.get(browse)
            if cached is not None:
                expires_at, rows = cached
                if expires_at > now:
                    client_cache.move_to_end(browse)
                    return list(rows)
                del client_cache[browse]
    check_stopping()
    try:
        rows = artist_model.youtube_neighbors(client.get_artist(browse))
    except (WorkClosing, WorkBudgetExceeded):
        raise
    except Exception:
        logger.debug('Related artist page unavailable for %s', browse, exc_info=True)
        return []
    with _CACHE_LOCK:
        try:
            client_cache = _CACHE.get(client)
            if client_cache is None:
                client_cache = OrderedDict()
                _CACHE[client] = client_cache
            client_cache[browse] = (time.monotonic() + _CACHE_TTL_SECONDS, list(rows))
            client_cache.move_to_end(browse)
            while len(client_cache) > _CACHE_MAX_ENTRIES:
                client_cache.popitem(last=False)
        except TypeError:
            pass
    return list(rows)
