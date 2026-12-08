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
from yt_playlist.egress import WIKIDATA_QUERY_URL as API
from yt_playlist.integrations.base import Availability, BaseIAO, IntegrationUnavailable
from yt_playlist.util import net

USER_AGENT = 'TuneConsole/0.1 (https://github.com/reubenfirmin/TuneConsole; rf@4rc.io)'
TIMEOUT_S = 10
MAX_ROWS = 129
CACHE_SIZE = 1024


def entity_id(value):
    if not isinstance(value, str):
        return None
    return value if re.fullmatch(r'Q[1-9][0-9]*', value) else None


class WikidataIAO(BaseIAO):
    provider_name = 'wikidata'
    min_interval = 1.0
    cache_size = CACHE_SIZE
    configured = True

    def _deferred(self, wait, *, outage=True):
        return self._unavailable_error(wait, outage=outage, record=net.record_probe_failure)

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
        with self._inflight.key(key):
            with self._lock:
                cached = self._cache.get(key)
                if cached and self.monotonic() < cached[1]:
                    self._cache.move_to_end(key)
                    return deepcopy(cached[0])
                key_wait = self._waits.get(key, Availability())
            admitted = self.availability()
            wait, outage = max(((admitted, True), (key_wait, False)),
                               key=lambda item: item[0].retry_at)
            if not wait.ready(self.now()):
                raise self._deferred(wait, outage=outage)
            self.pacer.wait()
            check_cancellable_work()
            admitted = self.availability()
            with self._lock:
                key_wait = self._waits.get(key, Availability())
            wait, outage = max(((admitted, True), (key_wait, False)),
                               key=lambda item: item[0].retry_at)
            if not wait.ready(self.now()):
                raise self._deferred(wait, outage=outage)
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
                message = self._http_message('Wikidata', exc)
                if outage:
                    retry_at = self._handle_outage(net.retry_after(exc, now), message, now=now, state=state)
                else:
                    retry_at = now + 30
                    self._record_wait(key, Availability(retry_at, message), limit=CACHE_SIZE)
                raise self._deferred(Availability(retry_at, message), outage=outage) from exc
            if state:
                state.clear_integration_cooldown('wikidata', admitted.retry_at)
            cached_value = deepcopy(rows)
            with self._lock:
                self._failures = 0
                self._availability = Availability()
                self._waits.pop(key, None)
                self._cache[key] = (cached_value, self.monotonic() + (86400 if rows else 3600))
                while len(self._cache) > CACHE_SIZE:
                    self._cache.popitem(last=False)
            return rows
