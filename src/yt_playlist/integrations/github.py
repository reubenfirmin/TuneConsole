"""Public latest-release access; installation and version policy live elsewhere."""
import json
import logging
import math
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy

from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing, check_cancellable_work
from yt_playlist.integrations.base import Availability, BaseIAO, IntegrationUnavailable
from yt_playlist.util import net

RELEASES_URL = 'https://api.github.com/repos/reubenfirmin/TuneConsole/releases/latest'
USER_AGENT = 'yt-playlist-updatecheck'
TIMEOUT_S = 8
CACHE_TTL = 60
MAX_RESPONSE_BYTES = 1024 * 1024
_LOG = logging.getLogger(__name__)


class GitHubReleasesIAO(BaseIAO):
    """Serialize public release reads and share one bounded result and cooldown."""

    provider_name = 'github'
    min_interval = 1.0
    configured = True

    def __init__(self, *, now_fn=time.time, monotonic_fn=time.monotonic, open_fn=None, pacer=None):
        super().__init__(now_fn=now_fn, monotonic_fn=monotonic_fn, open_fn=open_fn, pacer=pacer)
        self._cached = None

    @staticmethod
    def _reset_at(headers, now):
        if not headers or headers.get('X-RateLimit-Remaining') != '0':
            return 0
        try:
            reset = float(headers.get('X-RateLimit-Reset'))
            return reset if math.isfinite(reset) and reset > now else 0
        except (ValueError, TypeError):
            return 0

    def _defer(self, retry_at, message):
        return Availability(self._record_outage(retry_at, message, now=self.now()), message)

    def _unavailable(self, wait):
        error = IntegrationUnavailable('github', wait.error or 'GitHub release access is backing off',
                                       wait.retry_at)
        net.record_probe_failure(error)
        with self._lock:
            cached = self._cached
        if cached and cached[0] is not None:
            return deepcopy(cached[0])
        raise error

    @staticmethod
    def _decode(response):
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError('GitHub release response exceeds the byte limit')
        data = json.loads(raw)
        if (not isinstance(data, dict) or 'message' in data or 'error' in data
                or not isinstance(data.get('tag_name'), str) or not data['tag_name'].strip()
                or len(data['tag_name']) > 256
                or any(field in data and data[field] is not False for field in ('draft', 'prerelease'))):
            raise ValueError('GitHub latest-release response is invalid')
        # Nothing else in the release response is needed by update consumers.
        return {'tag_name': data['tag_name']}

    def latest_release(self):
        check_cancellable_work()
        with self._lock:
            check_cancellable_work()
            if self._cached and self.monotonic() < self._cached[1]:
                return deepcopy(self._cached[0])
        with self._inflight.key('latest'):
            with self._lock:
                check_cancellable_work()
                if self._cached and self.monotonic() < self._cached[1]:
                    return deepcopy(self._cached[0])
            availability = self.availability()
            if not availability.ready(self.now()):
                return self._unavailable(availability)
            self.pacer.wait()
            check_cancellable_work()
            availability = self.availability()
            if not availability.ready(self.now()):
                return self._unavailable(availability)
            request = urllib.request.Request(RELEASES_URL,
                headers={'User-Agent': USER_AGENT, 'Accept': 'application/vnd.github+json'}, method='GET')
            headers = None
            try:
                with (self.open or urllib.request.urlopen)(request, timeout=TIMEOUT_S) as response:
                    headers = getattr(response, 'headers', None)
                    data = self._decode(response)
            except (WorkClosing, WorkBudgetExceeded):
                raise
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
                    data = None  # The public repository has no latest release.
                else:
                    with self._lock:
                        self._failures += 1
                        failures = self._failures
                    now = self.now()
                    message = ('GitHub release HTTP ' + str(exc.code)
                               if isinstance(exc, urllib.error.HTTPError)
                               else 'GitHub release ' + type(exc).__name__)
                    wait = self._defer(max(now + min(3600, 60 * 2 ** min(failures - 1, 6)),
                        net.retry_after(exc, now), self._reset_at(getattr(exc, 'headers', None), now)), message)
                    _LOG.info('GitHub latest-release outcome=retry retry_at=%.3f', wait.retry_at)
                    return self._unavailable(wait)
            state = self._scope.get()
            if state is not None:
                state.clear_integration_cooldown('github', availability.retry_at)
            cached_value = deepcopy(data)
            with self._lock:
                self._failures = 0
                self._availability = Availability()
                self._cached = (cached_value, self.monotonic() + CACHE_TTL)
            reset_at = self._reset_at(headers, self.now())
            if reset_at:
                self._defer(reset_at, 'GitHub public request budget exhausted')
            _LOG.debug('GitHub latest-release outcome=success')
            return data
