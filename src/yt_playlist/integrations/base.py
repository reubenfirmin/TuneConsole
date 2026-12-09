"""Vendor access outcomes and shared request pacing."""
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from yt_playlist.util.net import IntegrationUnavailable


@dataclass(frozen=True)
class Availability:
    retry_at: float = 0
    error: str = ''

    def ready(self, now):
        return self.retry_at <= now


class AccessState:
    """Narrow infrastructure access-state port for an IAO's provider cooldown.

    An IAO's own pacing/availability/cache are legitimate IAO concerns; the
    durable cooldown it reads/writes across requests and processes is not --
    it belongs to the application's enrichment-state controller. This exposes
    exactly those three operations, so an IAO never holds a whole Store or
    repo-shaped service locator, only this.
    """

    __slots__ = ('_enrichment_state',)

    def __init__(self, enrichment_state):
        self._enrichment_state = enrichment_state

    @classmethod
    def for_store(cls, store):
        # A bounded fake lacking enrichment_state (e.g. in core/updatecheck.py's
        # own tests) means no persisted cooldown is available, not an error.
        if store is None:
            return None
        enrichment_state = getattr(store, 'enrichment_state', None)
        return None if enrichment_state is None else cls(enrichment_state)

    def integration_cooldown(self, provider):
        if self._enrichment_state is None:
            return None
        return self._enrichment_state.integration_cooldown(provider)

    def defer_integration(self, provider, *, now, retry_after, error):
        if self._enrichment_state is None:
            return None
        return self._enrichment_state.defer_integration(provider, now=now, retry_after=retry_after, error=error)

    def clear_integration_cooldown(self, provider, admitted_deadline):
        if self._enrichment_state is None:
            return None
        return self._enrichment_state.clear_integration_cooldown(provider, admitted_deadline)


class CredentialedAccessState(AccessState):
    """Cooldown state and an explicit current-credential admission capability."""

    __slots__ = ('credential',)

    def __init__(self, enrichment_state, credential):
        super().__init__(enrichment_state)
        self.credential = credential

    @classmethod
    def for_store(cls, store, credential):
        if store is None:
            return None
        return cls(getattr(store, 'enrichment_state', None), credential)


class RateLimiter:
    """Space request slots across threads; each vendor owns its interval."""

    def __init__(self, min_interval):
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._last_call = 0.0

    def wait(self, min_interval=None):
        from yt_playlist.core.activity import check_cancellable_work
        from yt_playlist.core.worker_coordinator import require_compute_phase
        require_compute_phase()
        check_cancellable_work()
        interval = self.min_interval if min_interval is None else min_interval
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._last_call + interval)
            self._last_call = slot
        remaining = slot - now
        while remaining > 0:
            check_cancellable_work()
            chunk = min(remaining, 0.05)
            before = time.monotonic()
            time.sleep(chunk)
            elapsed = time.monotonic() - before
            remaining -= max(elapsed, chunk)
        check_cancellable_work()


class InFlight:
    """Coalesce concurrent requests for the same cache key without blocking other keys."""

    def __init__(self):
        self._lock = threading.Lock()
        self._waiters = {}

    @contextmanager
    def key(self, key):
        from yt_playlist.core.activity import check_cancellable_work
        while True:
            check_cancellable_work()
            with self._lock:
                event = self._waiters.get(key)
                if event is None:
                    event = threading.Event()
                    self._waiters[key] = event
                    break
            while not event.wait(timeout=0.05):
                check_cancellable_work()
        try:
            yield
        finally:
            with self._lock:
                self._waiters.pop(key, None)
                event.set()


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects on credentialed endpoints so headers never leak."""

    def redirect_request(self, *args, **kwargs):
        return None


class BaseIAO:
    """Shared scope, cooldown merging, exponential backoff, and bounded caches for vendor IAOs."""

    provider_name = ''
    min_interval = 0.0
    configured = True
    cache_size = 512

    def __init__(self, *, now_fn=time.time, monotonic_fn=time.monotonic, open_fn=None, pacer=None):
        self.now = now_fn
        self.monotonic = monotonic_fn
        self.open = open_fn
        self.pacer = pacer or RateLimiter(self.min_interval)
        self._lock = threading.RLock()
        self._scope = ContextVar(f'{self.provider_name}_access_scope', default=None)
        self._availability = Availability()
        self._failures = 0
        self._cache = OrderedDict()
        self._waits = OrderedDict()
        self._inflight = InFlight()

    @contextmanager
    def context(self, state=None):
        token = self._scope.set(state) if state is not None else None
        try:
            yield self
        finally:
            if token is not None:
                self._scope.reset(token)

    def _credential(self):
        state = self._scope.get()
        return state.credential() if state is not None and hasattr(state, 'credential') else None

    def _merge_availability(self, current, *, provider_name=None, state=None):
        scope_state = self._scope.get() if state is None else state
        saved = (scope_state.integration_cooldown(provider_name or self.provider_name)
                 if scope_state is not None else None)
        if saved and saved['retry_at'] > current.retry_at:
            return Availability(saved['retry_at'], saved['error'])
        return current

    @staticmethod
    def _auth_tag(credential):
        return credential.hex()[:16] if credential else ''

    @classmethod
    def _encode_auth_error(cls, credential, message):
        return f'{cls._auth_tag(credential)}|{message}'

    @classmethod
    def _decode_auth_error(cls, credential, saved):
        if not saved or not credential:
            return None
        prefix = f'{cls._auth_tag(credential)}|'
        error = saved.get('error') or ''
        if not error.startswith(prefix):
            return None
        return Availability(saved['retry_at'], error[len(prefix):])

    def _auth_cooldown(self, credential, *, provider_name=None, state=None):
        scope_state = self._scope.get() if state is None else state
        if scope_state is None or not credential:
            return Availability(), None
        saved = scope_state.integration_cooldown(provider_name or f'{self.provider_name}:auth')
        decoded = self._decode_auth_error(credential, saved)
        return (decoded or Availability()), saved

    def _record_auth_failure(self, credential, retry_at, message, *, now, provider_name=None, state=None):
        scope_state = self._scope.get() if state is None else state
        if scope_state is None or not credential:
            return Availability(retry_at, message)
        target = provider_name or f'{self.provider_name}:auth'
        saved = scope_state.integration_cooldown(target)
        if saved and self._decode_auth_error(credential, saved) is None:
            scope_state.clear_integration_cooldown(target, saved['retry_at'])
        persisted = scope_state.defer_integration(
            target, now=now, retry_after=retry_at, error=self._encode_auth_error(credential, message))
        return Availability(persisted['retry_at'], message)

    def _clear_auth_cooldown(self, saved, *, provider_name=None, state=None):
        scope_state = self._scope.get() if state is None else state
        if scope_state is None or not saved:
            return
        scope_state.clear_integration_cooldown(provider_name or f'{self.provider_name}:auth', saved['retry_at'])

    def availability(self):
        with self._lock:
            current = self._availability
        return self._merge_availability(current)

    @staticmethod
    def _bounded_put(entries, key, value, limit):
        entries[key] = value
        entries.move_to_end(key)
        while len(entries) > limit:
            entries.popitem(last=False)

    @staticmethod
    def _http_message(label, exc):
        if isinstance(exc, urllib.error.HTTPError):
            return f'{label} HTTP {exc.code}'
        return f'{label} {type(exc).__name__}'

    @staticmethod
    def _backoff_deadline(retry_after, now, *, base_delay=30, max_delay=3600, max_exp=7, failures=None):
        retry_at = max(now + base_delay, retry_after)
        if failures is not None:
            retry_at = max(retry_at, now + min(max_delay, base_delay * 2 ** min(failures - 1, max_exp)))
        return retry_at

    def _record_outage(self, retry_at, message, *, now, provider_name=None, state=None):
        scope_state = self._scope.get() if state is None else state
        if scope_state is not None:
            saved = scope_state.defer_integration(
                provider_name or self.provider_name, now=now, retry_after=retry_at, error=message)
            retry_at = saved['retry_at']
        with self._lock:
            if retry_at >= self._availability.retry_at:
                self._availability = Availability(retry_at, message)
        return retry_at

    def _handle_outage(self, retry_after, message, *, now, base_delay=30, max_delay=3600, max_exp=7,
                       provider_name=None, state=None):
        with self._lock:
            self._failures += 1
            failures = self._failures
        retry_at = self._backoff_deadline(
            retry_after, now, base_delay=base_delay, max_delay=max_delay, max_exp=max_exp, failures=failures)
        return self._record_outage(retry_at, message, now=now, provider_name=provider_name, state=state)

    def _record_wait(self, key, value, *, limit=None):
        with self._lock:
            self._bounded_put(self._waits, key, value, self.cache_size if limit is None else limit)

    def _record_cache(self, key, value, *, limit=None):
        with self._lock:
            self._bounded_put(self._cache, key, value, self.cache_size if limit is None else limit)

    def _open_url(self, request, *, timeout, opener=None):
        return (opener or self.open or urllib.request.urlopen)(request, timeout=timeout)

    def _unavailable_error(self, wait, *, outage=True, deferred=False, fallback='', provider_name=None, record=None):
        error = IntegrationUnavailable(
            provider_name or self.provider_name, wait.error or fallback, wait.retry_at,
            outage=outage, deferred=deferred)
        if record is not None:
            record(error)
        return error
