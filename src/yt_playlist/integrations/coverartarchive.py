"""Cover Art Archive metadata admission; urllib retains its guarded redirect policy."""
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy

from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing, check_cancellable_work
from yt_playlist.integrations.base import Availability, BaseIAO, IntegrationUnavailable
from yt_playlist.util import net

API = 'https://coverartarchive.org'
USER_AGENT = 'yt-playlist/0.1 ( https://github.com/yt-playlist ; rf@4rc.io )'
TIMEOUT_S = 20
MIN_INTERVAL = .25
CACHE_SIZE = 1024
COVER_TTL = 86400
MISS_TTL = 21600
ERROR_RETRY = 60
MAX_ERROR_RETRY = 900
_LOG = logging.getLogger(__name__)


class CoverArtArchiveIAO(BaseIAO):
    provider_name = 'coverartarchive'
    min_interval = MIN_INTERVAL
    cache_size = CACHE_SIZE

    @staticmethod
    def _validate(data):
        if (not isinstance(data, dict) or data.get('error') is not None
                or not isinstance(data.get('images'), list)):
            raise ValueError('Cover Art Archive response has no images list')
        for image in data['images']:
            if not isinstance(image, dict) or not isinstance(image.get('front'), bool):
                raise ValueError('Cover Art Archive image is malformed')
            thumbs = image.get('thumbnails', {})
            if not isinstance(thumbs, dict):
                raise ValueError('Cover Art Archive thumbnails are malformed')
            urls = [image.get('image'), *thumbs.values()]
            if any(url is not None and not isinstance(url, str) for url in urls):
                raise ValueError('Cover Art Archive image URL is malformed')
            if image['front'] and not any((thumbs.get('500'), thumbs.get('large'),
                                           thumbs.get('250'), image.get('image'))):
                raise ValueError('Cover Art Archive front image has no URL')

    def _error(self, wait, *, outage=True):
        error = IntegrationUnavailable('coverartarchive', wait.error, wait.retry_at, outage=outage)
        net.record_probe_failure(error)
        return error

    def release(self, identity):
        if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,128}', identity):
            raise ValueError('Unsupported Cover Art Archive release')
        check_cancellable_work()
        with self._lock:
            check_cancellable_work()
            cached = self._cache.get(identity)
            if cached and self.monotonic() < cached[1]:
                self._cache.move_to_end(identity)
                return deepcopy(cached[0])
        with self._inflight.key(identity):
            with self._lock:
                check_cancellable_work()
                cached = self._cache.get(identity)
                if cached and self.monotonic() < cached[1]:
                    self._cache.move_to_end(identity)
                    return deepcopy(cached[0])
                request_wait = self._waits.get(identity, (Availability(), False, 0))
                failures = self._failures
            admitted = self.availability()
            wait, outage, _ = max(((admitted, True, failures), request_wait),
                                  key=lambda value: value[0].retry_at)
            if wait.ready(self.now()):
                self.pacer.wait()
                check_cancellable_work()
                admitted = self.availability()
                with self._lock:
                    request_wait = self._waits.get(identity, (Availability(), False, 0))
                    failures = self._failures
                wait, outage, _ = max(((admitted, True, failures), request_wait),
                                      key=lambda value: value[0].retry_at)
            if not wait.ready(self.now()):
                error = self._error(wait, outage=outage)
                if cached and cached[2]:
                    with self._lock:
                        if identity in self._cache:
                            self._cache.move_to_end(identity)
                    return deepcopy(cached[0])
                raise error
            request = urllib.request.Request(f'{API}/release/{identity}',
                headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
            started = self.monotonic()
            try:
                with (self.open or urllib.request.urlopen)(request, timeout=TIMEOUT_S) as response:
                    data = json.load(response)
                self._validate(data)
            except (WorkClosing, WorkBudgetExceeded):
                raise
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
                    exc.close()
                    data = {'images': []}
                else:
                    error = self._failed(exc, identity, request_wait[2])
                    if isinstance(exc, urllib.error.HTTPError):
                        exc.close()
                    _LOG.info('Cover Art Archive outcome=retry retry_at=%.3f elapsed=%.3f',
                              error.retry_at, self.monotonic() - started)
                    if cached and cached[2]:
                        with self._lock:
                            if identity in self._cache:
                                self._cache.move_to_end(identity)
                        return deepcopy(cached[0])
                    raise error from exc
            state = self._scope.get()
            if state:
                state.clear_integration_cooldown('coverartarchive', admitted.retry_at)
            useful = any(image['front'] for image in data['images'])
            cached_value = deepcopy(data)
            with self._lock:
                self._failures = 0
                self._availability = Availability()
                self._waits.pop(identity, None)
                self._cache[identity] = (cached_value, self.monotonic() +
                                         (COVER_TTL if useful else MISS_TTL), useful)
                self._cache.move_to_end(identity)
                while len(self._cache) > CACHE_SIZE:
                    self._cache.popitem(last=False)
            return data

    def _failed(self, exc, identity, previous_failures):
        now = self.now()
        outage = net.provider_outage(exc)
        with self._lock:
            failures = min((self._failures if outage else previous_failures) + 1, 5)
            if outage:
                self._failures = failures
        message = self._http_message('Cover Art Archive', exc)
        retry_at = self._backoff_deadline(
            net.retry_after(exc, now), now, base_delay=ERROR_RETRY, max_delay=MAX_ERROR_RETRY,
            max_exp=4, failures=failures)
        if outage:
            retry_at = self._record_outage(retry_at, message, now=now)
        wait = Availability(retry_at, message)
        self._record_wait(identity, (wait, outage, failures), limit=CACHE_SIZE)
        return self._error(wait, outage=outage)
