"""Exact-identifier Wikidata access, with shared responses and retry admission."""
import gzip
import json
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
from uuid import UUID

from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing, check_cancellable_work
from yt_playlist.integrations.base import Availability, IntegrationUnavailable, RateLimiter
from yt_playlist.util import net

API = 'https://query.wikidata.org/sparql'
USER_AGENT = 'TuneConsole/0.1 (https://github.com/reubenfirmin/TuneConsole; rf@4rc.io)'
TIMEOUT_S = 10
MAX_ROWS = 129
CACHE_SIZE = 1024


def entity_id(value):
    if not isinstance(value, str):
        return None
    return value if re.fullmatch(r'Q[1-9][0-9]*', value) else None


class WikidataIAO:
    configured = True

    def __init__(self, *, now_fn=time.time, monotonic_fn=time.monotonic, open_fn=None, pacer=None):
        self.now, self.monotonic, self.open = now_fn, monotonic_fn, open_fn
        self.pacer = pacer or RateLimiter(1)
        self._lock = threading.RLock()
        self._scope = ContextVar('wikidata_access_scope', default=None)
        self._availability = Availability()
        self._cache, self._waits = OrderedDict(), OrderedDict()
        self._failures = 0

    @contextmanager
    def context(self, state=None):
        token = self._scope.set(state) if state is not None else None
        try:
            yield self
        finally:
            if token is not None:
                self._scope.reset(token)

    def availability(self):
        with self._lock:
            state = self._scope.get()
            saved = state.integration_cooldown('wikidata') if state else None
            if saved and saved['retry_at'] > self._availability.retry_at:
                return Availability(saved['retry_at'], saved['error'])
            return self._availability

    @staticmethod
    def _deferred(wait, *, outage=True):
        error = IntegrationUnavailable('wikidata', wait.error, wait.retry_at, outage=outage)
        net.record_probe_failure(error)
        return error

    def genres(self, kind, mbid, *, entity=None):
        """Return native bindings for one MB identity, optionally narrowed by an exact link."""
        if kind not in ('recording', 'work', 'artist'):
            raise ValueError('Unsupported Wikidata identity')
        mbid = str(UUID(mbid))
        if entity is not None and entity_id(entity) is None:
            raise ValueError('Unsupported Wikidata entity')
        property_id = {'recording': 'P4404', 'work': 'P435', 'artist': 'P434'}[kind]
        restriction = f'VALUES ?item {{ wd:{entity} }}' if entity else ''
        query = f'''PREFIX wd: <http://www.wikidata.org/entity/>
        PREFIX wdt: <http://www.wikidata.org/prop/direct/>
        PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
        SELECT DISTINCT ?item ?mbid ?genre ?genreLabel WHERE {{
          VALUES ?mbid {{ "{mbid}" }}
          {restriction}
          ?item wdt:{property_id} ?mbid .
          OPTIONAL {{ ?item wdt:P136 ?genre .
            OPTIONAL {{ ?genre rdfs:label ?genreLabel . FILTER(LANG(?genreLabel) = "en") }}
          }}
        }} LIMIT {MAX_ROWS}'''
        key = (kind, mbid, entity)
        check_cancellable_work()
        with self._lock:
            cached = self._cache.get(key)
            if cached and self.monotonic() < cached[1]:
                self._cache.move_to_end(key)
                return deepcopy(cached[0])
            admitted = self.availability()
            wait, outage = max(((admitted, True), (self._waits.get(key, Availability()), False)),
                               key=lambda item: item[0].retry_at)
            if not wait.ready(self.now()):
                raise self._deferred(wait, outage=outage)
            self.pacer.wait()
            check_cancellable_work()
            admitted = self.availability()
            if not admitted.ready(self.now()):
                raise self._deferred(admitted)
            request = urllib.request.Request(API + '?' + urllib.parse.urlencode(
                {'query': query, 'format': 'json', 'timeout': TIMEOUT_S * 1000}), headers={
                    'User-Agent': USER_AGENT, 'Accept': 'application/sparql-results+json',
                    'Accept-Encoding': 'gzip'})
            state = self._scope.get()
            try:
                with (self.open or urllib.request.urlopen)(request, timeout=TIMEOUT_S) as response:
                    body = response.read()
                    if response.headers.get('Content-Encoding') == 'gzip':
                        body = gzip.decompress(body)
                    data = json.loads(body)
                rows = data['results']['bindings']
                if (not isinstance(rows, list) or len(rows) > MAX_ROWS
                        or any(not isinstance(row, dict) or not all(
                            isinstance(value, dict) and isinstance(value.get('value'), str)
                            for value in row.values()) or not {'item', 'mbid'} <= row.keys() for row in rows)):
                    raise ValueError('Invalid Wikidata bindings')
            except (WorkClosing, WorkBudgetExceeded):
                raise
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                now = self.now()
                outage = net.provider_outage(exc)
                message = ('Wikidata HTTP ' + str(exc.code) if isinstance(exc, urllib.error.HTTPError)
                           else 'Wikidata ' + type(exc).__name__)
                if outage:
                    self._failures += 1
                    retry_at = max(now + min(3600, 30 * 2 ** min(self._failures - 1, 7)),
                                   net.retry_after(exc, now))
                    if state:
                        retry_at = state.defer_integration('wikidata', now=now,
                            retry_after=retry_at, error=message)['retry_at']
                    self._availability = Availability(retry_at, message)
                else:
                    retry_at = now + 30
                    self._waits[key] = Availability(retry_at, message)
                    while len(self._waits) > CACHE_SIZE:
                        self._waits.popitem(last=False)
                raise self._deferred(Availability(retry_at, message), outage=outage) from exc
            self._failures = 0
            self._availability = Availability()
            self._waits.pop(key, None)
            if state:
                state.clear_integration_cooldown('wikidata', admitted.retry_at)
            self._cache[key] = (deepcopy(rows), self.monotonic() + (86400 if rows else 3600))
            while len(self._cache) > CACHE_SIZE:
                self._cache.popitem(last=False)
            return rows
