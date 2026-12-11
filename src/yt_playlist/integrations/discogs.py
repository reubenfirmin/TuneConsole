"""Discogs access admission for authenticated searches and public release facts."""
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from hashlib import sha256

from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing, check_cancellable_work
from yt_playlist.integrations.base import Availability, BaseIAO, IntegrationUnavailable
from yt_playlist.util import net

API = 'https://api.discogs.com'
USER_AGENT = 'yt-playlist/0.1 +https://4rc.io'
TIMEOUT_S = 20
CACHE_SIZE = 512
POSITIVE_TTL = 86400
MISS_TTL = 3600
_LOG = logging.getLogger(__name__)


class DiscogsIAO(BaseIAO):
    provider_name = 'discogs'
    min_interval = 2.5
    cache_size = CACHE_SIZE

    def token(self):
        return self._credential()

    def search(self, params, *, tok=None, timeout=TIMEOUT_S):
        return self.get('database/search', params, tok, timeout=timeout)

    def release(self, identity, *, tok=None, timeout=TIMEOUT_S):
        return self.get(f'releases/{identity}', {}, tok, timeout=timeout)

    def master(self, identity, *, tok=None, timeout=TIMEOUT_S):
        return self.get(f'masters/{identity}', {}, tok, timeout=timeout)

    @staticmethod
    def _validate(path, data):
        def text(row, field, *, required=False):
            value = row.get(field)
            if (required and not value) or (value is not None and not isinstance(value, str)):
                raise ValueError(f'Discogs has an invalid {field}')

        def rows(row, field):
            values = row.get(field)
            if values is None:
                return []
            if not isinstance(values, list) or any(not isinstance(value, dict) for value in values):
                raise ValueError(f'Discogs has invalid {field}')
            return values

        if not isinstance(data, dict):
            raise ValueError('Discogs response is not an object')
        if path == 'database/search':
            results = data.get('results')
            if not isinstance(results, list) or any(not isinstance(row, dict) for row in results):
                raise ValueError('Discogs search has no valid results')
            for row in results:
                text(row, 'title', required=True)
                if not re.fullmatch(r'[1-9]\d*', str(row.get('id', ''))):
                    raise ValueError('Discogs search has an invalid identity')
                for field in ('genre', 'style'):
                    values = row.get(field) if row.get(field) is not None else []
                    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                        raise ValueError('Discogs search has invalid tags')
            return
        if str(data.get('id')) != path.split('/')[1]:
            raise ValueError('Discogs response has a different or missing identity')
        if path.startswith('artists/'):
            text(data, 'name', required=True)
            urls = data.get('urls', [])
            if not isinstance(urls, list) or any(not isinstance(url, str) for url in urls):
                raise ValueError('Discogs artist has invalid URLs')
            return
        text(data, 'title', required=True)
        text(data, 'notes')
        text(data, 'uri')
        if not rows(data, 'artists'):
            raise ValueError('Discogs response has no artists')
        for field in ('artists', 'labels'):
            for row in rows(data, field):
                text(row, 'name', required=True)
        community = data.get('community')
        if community is not None:
            if not isinstance(community, dict):
                raise ValueError('Discogs has invalid community ratings')
            if community.get('rating') is not None and not isinstance(community['rating'], dict):
                raise ValueError('Discogs has invalid community ratings')
        if data.get('main_release') is not None and not re.fullmatch(r'[1-9]\d*', str(data['main_release'])):
            raise ValueError('Discogs has an invalid main release')
        pending = [(data, 0)]
        while pending:
            row, depth = pending.pop()
            if depth > 32:
                raise ValueError('Discogs track nesting is too deep')
            text(row, 'title')
            text(row, 'type_')
            for artist in rows(row, 'artists'):
                text(artist, 'name', required=True)
            pending.extend((track, depth + 1) for track in rows(row, 'tracklist') + rows(row, 'sub_tracks'))

    def _error(self, wait, *, outage=True):
        error = IntegrationUnavailable('discogs', wait.error, wait.retry_at, outage=outage)
        net.record_probe_failure(error)
        return error

    def get(self, path, params, tok=None, *, timeout=TIMEOUT_S):
        if path != 'database/search' and not re.fullmatch(r'(?:masters|releases|artists)/[1-9]\d*', path):
            raise ValueError('Unsupported Discogs resource')
        params = {key: value for key, value in params.items() if key != 'token'}
        search = path == 'database/search'
        check_cancellable_work()
        scoped = hasattr(self._scope.get(), 'credential')
        configured = self.token() if scoped else tok
        digest = sha256(configured.encode()).digest() if configured else None
        if search and not configured:
            raise self._error(Availability(self.now() + 30,
                'Discogs search requires a token'), outage=False)
        # Public responses have user_data removed before sharing. Search cache
        # identity includes the credential digest; no token enters cache keys.
        key = (path, tuple(sorted((name, str(value)) for name, value in params.items())),
               digest if search else None)
        with self._lock:
            check_cancellable_work()
            cached = self._cache.get(key)
            if cached and self.monotonic() < cached[1]:
                self._cache.move_to_end(key)
                _LOG.debug('Discogs request endpoint=%s outcome=cache', path.split('/')[0])
                return deepcopy(cached[0])
        credential_changed = False
        with self._inflight.key(key):
            with self._lock:
                check_cancellable_work()
                auth_wait = self._waits.get(('credential', digest), (Availability(), False))[0]
                cached = self._cache.get(key)
                if cached and self.monotonic() < cached[1]:
                    self._cache.move_to_end(key)
                    _LOG.debug('Discogs request endpoint=%s outcome=cache', path.split('/')[0])
                    return deepcopy(cached[0])
                key_wait = self._waits.get(key, (Availability(), False))
            persisted_auth, auth_saved = self._auth_cooldown(digest)
            if persisted_auth.retry_at > auth_wait.retry_at:
                auth_wait = persisted_auth
            # A known bad optional token must not prevent unrelated public reads.
            used_token = configured if search or auth_wait.ready(self.now()) else None
            availability = self.availability()
            candidates = [(availability, True), key_wait]
            if search:
                candidates.append((auth_wait, False))
            wait, outage = max(candidates, key=lambda value: value[0].retry_at)
            if wait.ready(self.now()):
                self.pacer.wait(1.1 if used_token else 2.5)
                check_cancellable_work()
                availability = self.availability()
                with self._lock:
                    key_wait = self._waits.get(key, (Availability(), False))
                    auth_wait = self._waits.get(('credential', digest), (Availability(), False))[0]
                persisted_auth, auth_saved = self._auth_cooldown(digest)
                if persisted_auth.retry_at > auth_wait.retry_at:
                    auth_wait = persisted_auth
                used_token = configured if search or auth_wait.ready(self.now()) else None
                candidates = [(availability, True), key_wait]
                if search:
                    candidates.append((auth_wait, False))
                wait, outage = max(candidates, key=lambda value: value[0].retry_at)
            if not wait.ready(self.now()):
                error = self._error(wait, outage=outage)
                _LOG.debug('Discogs request endpoint=%s outcome=deferred retry_at=%.3f',
                           path.split('/')[0], error.retry_at)
                if cached and cached[2]:
                    with self._lock:
                        if key in self._cache:
                            self._cache.move_to_end(key)
                    return deepcopy(cached[0])
                raise error
            if scoped and self.token() != configured:
                credential_changed = True
            if not credential_changed:
                request_params = {**params, **({'token': used_token} if used_token else {})}
                request = urllib.request.Request(API + '/' + path +
                    ('?' + urllib.parse.urlencode(request_params) if request_params else ''),
                    headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
                started = self.monotonic()
                try:
                    with (self.open or urllib.request.urlopen)(request, timeout=timeout) as response:
                        data = json.load(response)
                    self._validate(path, data)
                    if not search:
                        data.pop('user_data', None)
                except (WorkClosing, WorkBudgetExceeded):
                    raise
                except Exception as exc:
                    if isinstance(exc, urllib.error.HTTPError):
                        exc.close()
                    if not search and isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
                        data = {}
                    else:
                        error = self._failed(exc, key, digest if used_token else None)
                        _LOG.info('Discogs request endpoint=%s outcome=retry retry_at=%.3f elapsed=%.3f',
                                  path.split('/')[0], error.retry_at, self.monotonic() - started)
                        if cached and cached[2]:
                            with self._lock:
                                if key in self._cache:
                                    self._cache.move_to_end(key)
                            return deepcopy(cached[0])
                        raise error from exc
                state = self._scope.get()
                if state:
                    state.clear_integration_cooldown('discogs', availability.retry_at)
                    if used_token:
                        self._clear_auth_cooldown(auth_saved, state=state)
                useful = bool(data.get('results')) if search else bool(data)
                cached_value = deepcopy(data)
                with self._lock:
                    self._failures = 0
                    self._availability = Availability()
                    self._waits.pop(key, None)
                    if used_token:
                        self._waits.pop(('credential', digest), None)
                    self._cache[key] = (cached_value, self.monotonic() +
                                        (POSITIVE_TTL if useful else MISS_TTL), useful)
                    self._cache.move_to_end(key)
                    while len(self._cache) > CACHE_SIZE:
                        self._cache.popitem(last=False)
                _LOG.debug('Discogs request endpoint=%s outcome=success elapsed=%.3f',
                           path.split('/')[0], self.monotonic() - started)
                return data
        return self.get(path, params, timeout=timeout)

    def _failed(self, exc, key, credential):
        now = self.now()
        outage = net.provider_outage(exc)
        auth = credential is not None and isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403)
        message = self._http_message('Discogs', exc)
        retry_after = net.retry_after(exc, now)
        if outage:
            retry_at = self._handle_outage(retry_after, message, now=now)
            wait = Availability(retry_at, message)
        elif auth:
            retry_at = self._backoff_deadline(retry_after, now)
            wait = self._record_auth_failure(credential, retry_at, message, now=now)
        else:
            retry_at = self._backoff_deadline(retry_after, now)
            wait = Availability(retry_at, message)
        wait_key = ('credential', credential) if auth else key
        self._record_wait(wait_key, (wait, outage), limit=CACHE_SIZE)
        return self._error(wait, outage=outage)
