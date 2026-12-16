"""Public Spotify descriptions and artwork; no audio or authenticated API."""
import json
import logging
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar

from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing, check_cancellable_work
from yt_playlist.integrations.base import Availability, BaseIAO, IntegrationUnavailable
from yt_playlist.util import net

OEMBED_URL = 'https://open.spotify.com/oembed'
USER_AGENT = 'TuneConsole/0.1 (https://tuneconsole.com)'
TIMEOUT_S = 8
MIN_INTERVAL = .2  # Local admission policy, not a claim about Spotify's quota.
CACHE_SIZE = 512
POSITIVE_TTL = 86400
MISS_TTL = 3600
RETRY_S = 60
MAX_RESPONSE_BYTES = 256 * 1024
_LOG = logging.getLogger(__name__)


def canonical_album_url(url):
    if not isinstance(url, str) or len(url) > 2048:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    path = parts.path.rstrip('/').split('/')
    if (parts.scheme != 'https' or parts.netloc.lower() != 'open.spotify.com'
            or len(path) != 3 or path[1] != 'album'
            or not path[2].isascii() or not path[2].isalnum()):
        return None
    return f'https://open.spotify.com/album/{path[2]}'


def _sleep_cancellable(seconds):
    deadline = time.monotonic() + seconds
    while True:
        check_cancellable_work()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.05))


class SpotifyIAO(BaseIAO):
    """Own public transport, response sharing, admission and recoverable failure."""

    provider_name = 'spotify'
    min_interval = MIN_INTERVAL
    cache_size = CACHE_SIZE
    configured = True

    def clear_cache(self):
        """Discard response data without evading vendor availability."""
        with self._lock:
            self._cache.clear()

    @staticmethod
    def _put(cache, key, value):
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > CACHE_SIZE:
            cache.popitem(last=False)

    @staticmethod
    def _decode(response):
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError('Spotify oEmbed response exceeds the byte limit')
        data = json.loads(raw)
        if (not isinstance(data, dict) or 'error' in data
                or data.get('type') != 'rich' or data.get('version') != '1.0'
                or data.get('provider_name') != 'Spotify'
                or not isinstance(data.get('html'), str) or not isinstance(data.get('title'), str)):
            raise ValueError('Spotify oEmbed response is invalid')
        url = data.get('thumbnail_url')
        if url is None:
            return None  # A valid oEmbed can explicitly have no thumbnail.
        if not isinstance(url, str) or not url or len(url) > 2048:
            raise ValueError('Spotify thumbnail URL is invalid')
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ''
        if (parts.scheme != 'https' or parts.netloc.lower() != host
                or not any(host == domain or host.endswith('.' + domain)
                           for domain in ('scdn.co', 'spotifycdn.com'))):
            raise ValueError('Spotify thumbnail URL is not a public Spotify image')
        return url

    def _unavailable(self, key, cached, wait, *, outage):
        error = IntegrationUnavailable('spotify', wait.error or 'Spotify access is backing off',
                                       wait.retry_at, outage=outage)
        net.record_probe_failure(error)
        if cached and cached[0] is not None:
            with self._lock:
                if key in self._cache:
                    self._cache.move_to_end(key)
            return cached[0]
        raise error

    def _failed(self, key, exc):
        now = self.now()
        outage = net.provider_outage(exc)
        message = self._http_message('Spotify oEmbed', exc)
        retry_after = net.retry_after(exc, now)
        if outage and net.is_unreachable(exc):
            with self._lock:
                self._failures += 1
                failures = self._failures
            if failures < 3:
                retry_at = self._backoff_deadline(retry_after, now, base_delay=RETRY_S)
                wait = Availability(retry_at, message)
                self._record_wait(key, wait, limit=CACHE_SIZE)
                _LOG.info('Spotify oEmbed outcome=retry scope=key failures=%d retry_at=%.3f', failures, retry_at)
                return wait, False
            retry_at = self._backoff_deadline(retry_after, now, base_delay=RETRY_S, max_exp=6, failures=failures - 2)
            retry_at = self._record_outage(retry_at, message, now=now)
        elif outage:
            retry_at = self._handle_outage(retry_after, message, now=now, base_delay=RETRY_S, max_exp=6)
        else:
            retry_at = self._backoff_deadline(retry_after, now, base_delay=RETRY_S)
            self._record_wait(key, Availability(retry_at, message), limit=CACHE_SIZE)
        _LOG.info('Spotify oEmbed outcome=retry retry_at=%.3f', retry_at)
        return Availability(retry_at, message), outage

    def thumbnail(self, album_url):
        key = canonical_album_url(album_url)
        if key is None:
            return None
        url = OEMBED_URL + '?' + urllib.parse.urlencode({'url': key})
        return self._request(key, url, self._decode, 'application/json')

    def track_metadata(self, uri):
        prefix = 'spotify:track:'
        identity = uri[len(prefix):] if isinstance(uri, str) and uri.startswith(prefix) else ''
        if not identity or not identity.isascii() or not identity.isalnum():
            return None
        url = 'https://open.spotify.com/embed/track/' + identity
        return self._request(url, url, self._track_description, 'text/html')

    @staticmethod
    def _track_description(response):
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError('Spotify description exceeds the byte limit')
        match = re.search(rb'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', raw, re.S)
        if not match:
            raise ValueError('Spotify track description is missing')
        entity = json.loads(match[1]).get('props', {}).get('pageProps', {}).get('state', {}).get('data', {}).get('entity')
        if not isinstance(entity, dict):
            raise ValueError('Spotify track description is invalid')
        if entity.get('type') not in (None, 'track'):
            return None
        title = entity.get('name')
        artists = entity.get('artists')
        if not isinstance(title, str) or not isinstance(artists, list):
            return None  # A withdrawn track can have no public description.
        result = {'title': title, 'artists': [{'name': row['name']} for row in artists
                  if isinstance(row, dict) and isinstance(row.get('name'), str)]}
        duration = entity.get('duration')
        if type(duration) in (int, float) and math.isfinite(duration) and duration > 0:
            result['duration_s'] = duration / 1000
        return result

    def _request(self, key, url, decode, accept):
        check_cancellable_work()
        with self._lock:
            check_cancellable_work()
            cached = self._cache.get(key)
            if cached and self.monotonic() < cached[1]:
                self._cache.move_to_end(key)
                return cached[0]
        with self._inflight.key(key):
            with self._lock:
                check_cancellable_work()
                cached = self._cache.get(key)
                if cached and self.monotonic() < cached[1]:
                    self._cache.move_to_end(key)
                    return cached[0]
                key_wait = self._waits.get(key, Availability())
            availability = self.availability()
            wait, outage = max(((availability, True), (key_wait, False)),
                               key=lambda item: item[0].retry_at)
            if wait.ready(self.now()):
                self.pacer.wait()
                check_cancellable_work()
                availability = self.availability()
                with self._lock:
                    key_wait = self._waits.get(key, Availability())
                wait, outage = max(((availability, True), (key_wait, False)),
                                   key=lambda item: item[0].retry_at)
            if not wait.ready(self.now()):
                return self._unavailable(key, cached, wait, outage=outage)
            request = urllib.request.Request(url,
                headers={'User-Agent': USER_AGENT, 'Accept': accept}, method='GET')
            try:
                try:
                    with (self.open or urllib.request.urlopen)(request, timeout=TIMEOUT_S) as response:
                        thumbnail = decode(response)
                except (urllib.error.URLError, ConnectionError) as exc:
                    if isinstance(exc, urllib.error.HTTPError):
                        raise
                    _sleep_cancellable(0.5)
                    with (self.open or urllib.request.urlopen)(request, timeout=TIMEOUT_S) as response:
                        thumbnail = decode(response)
            except (WorkClosing, WorkBudgetExceeded):
                raise
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (404, 410):
                    thumbnail = None
                else:
                    wait, outage = self._failed(key, exc)
                    return self._unavailable(key, cached, wait, outage=outage)
            state = self._scope.get()
            if state is not None:
                state.clear_integration_cooldown('spotify', availability.retry_at)
            with self._lock:
                self._failures = 0
                self._availability = Availability()
                self._waits.pop(key, None)
                self._put(self._cache, key, (thumbnail, self.monotonic() +
                          (POSITIVE_TTL if thumbnail else MISS_TTL)))
            return thumbnail
