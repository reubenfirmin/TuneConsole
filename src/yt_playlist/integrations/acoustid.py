"""Paced AcoustID fingerprint lookup with application and user credentials."""
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
import json
from threading import Lock
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.integrations.base import Availability, IntegrationUnavailable, RateLimiter
from yt_playlist.integrations.musicbrainz import USER_AGENT
from yt_playlist.util import net


ENDPOINT = 'https://api.acoustid.org/v2/lookup'
CACHE_SIZE = 512
MAX_RESPONSE = 256 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@dataclass(frozen=True)
class FingerprintMatch:
    recording_id: str
    acoustid_id: str
    score: float
    title: str = ''
    artist: str = ''
    duration: int | None = None


def _matches(data):
    if not isinstance(data, dict) or data.get('status') != 'ok' or not isinstance(data.get('results'), list):
        raise ValueError('Invalid AcoustID response')
    matches = []
    for result in data['results']:
        score = result['score']
        if type(score) not in (int, float) or not 0 <= score <= 1:
            raise ValueError('Invalid AcoustID score')
        acoustid = str(UUID(result['id']))
        for recording in result.get('recordings') or []:
            title = recording.get('title')
            artists = ', '.join(artist['name'].strip() for artist in (recording.get('artists') or [])
                                if isinstance(artist.get('name'), str) and artist['name'].strip())
            duration = recording.get('duration')
            matches.append(FingerprintMatch(
                str(UUID(recording['id'])), acoustid, score,
                title.strip() if isinstance(title, str) else '', artists,
                duration if type(duration) is int and duration > 0 else None,
            ))
    return tuple(matches)


class AcoustIDIAO:
    def __init__(self, *, now=time.time, open_fn=None, pacer=None):
        self.now, self.open = now, open_fn
        self.pacer = pacer or RateLimiter(.35)
        self.lock = Lock()
        self.cache = OrderedDict()
        self.wait = Availability()
        self.credential_waits = OrderedDict()

    def lookup(self, fingerprint, duration, credentials):
        check_cancellable_work()
        with self.lock:
            client, user = credentials()
            if not client or not user:
                return ()
            digest = (sha256(client.encode()).digest(), sha256(user.encode()).digest())
            identity = (digest, duration, fingerprint)
            cached = self.cache.get(identity)
            if cached and self.now() < cached[0]:
                self.cache.move_to_end(identity)
                return cached[1]
            wait = max(self.wait, self.credential_waits.get(digest, Availability()),
                       key=lambda item: item.retry_at)
            if not wait.ready(self.now()):
                raise IntegrationUnavailable('acoustid', wait.error, wait.retry_at, outage=wait is self.wait)
            self.pacer.wait()
            check_cancellable_work()
            if credentials() != (client, user):
                raise IntegrationUnavailable('acoustid', 'AcoustID key changed', self.now(), outage=False)
            try:
                matches = self._request(fingerprint, duration, client, user)
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                now = self.now()
                outage = net.provider_outage(exc)
                retry_at = max(now + 60, net.retry_after(exc, now))
                reason = f'AcoustID HTTP {exc.code}' if isinstance(exc, HTTPError) else 'AcoustID lookup unavailable'
                if isinstance(exc, HTTPError):
                    exc.close()
                if outage:
                    self.wait = Availability(retry_at, reason)
                else:
                    self.credential_waits[digest] = Availability(retry_at, reason)
                    self.credential_waits.move_to_end(digest)
                    if len(self.credential_waits) > 64:
                        self.credential_waits.popitem(last=False)
                raise IntegrationUnavailable('acoustid', reason, retry_at, outage=outage) from exc
            self.cache[identity] = (self.now() + (86400 if matches else 3600), matches)
            self.cache.move_to_end(identity)
            if len(self.cache) > CACHE_SIZE:
                self.cache.popitem(last=False)
            return matches

    def _request(self, fingerprint, duration, client, user):
        body = urlencode({'client': client, 'user': user, 'fingerprint': fingerprint, 'duration': duration,
                          'meta': 'recordings', 'format': 'json'}).encode('ascii')
        request = Request(ENDPOINT, data=body, headers={'User-Agent': USER_AGENT,
            'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'}, method='POST')
        open_request = self.open or build_opener(_NoRedirect()).open
        with open_request(request, timeout=12) as response:
            body = response.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            raise ValueError('AcoustID response exceeded the size limit')
        return _matches(json.loads(body))
