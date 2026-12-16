"""The sole MusicBrainz HTTP boundary, shared by every application caller.

The request scope supplies persistence explicitly without binding a process-wide
vendor object to one Store. No database lock spans pacing or network I/O.
"""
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
from uuid import UUID

from yt_playlist.core.activity import WorkClosing, WorkBudgetExceeded, check_cancellable_work
from yt_playlist.integrations.base import Availability, BaseIAO, IntegrationUnavailable
from yt_playlist.util import net
from yt_playlist.util.recording_names import described

API = 'https://musicbrainz.org/ws/2'
USER_AGENT = 'yt-playlist/0.1 ( https://github.com/yt-playlist ; rf@4rc.io )'
TIMEOUT_S = 20
CACHE_SIZE = 1024
POSITIVE_TTL = 86400
MISS_TTL = 3600
_LOG = logging.getLogger(__name__)


def lucene_escape(text):
    """Keep supplied metadata literal in MusicBrainz's search syntax."""
    return "".join("\\" + c if c in '+-&|!(){}[]^"~*?:\\/' else c for c in (text or ""))


def _rate_limit_header(error, name):
    """Keep vendor throttle diagnostics in logs without trusting arbitrary header text."""
    value = error.headers.get(name) if isinstance(error, urllib.error.HTTPError) and error.headers else None
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,40}', value) else '-'


def _text(value):
    return value is None or isinstance(value, str)


def _list(data, field, valid):
    value = data.get(field)
    return field not in data or isinstance(value, list) and all(valid(item) for item in value)


def _identity(value):
    return (isinstance(value, str) and bool(value)
            and all(c.isascii() and (c.isalnum() or c == '-') for c in value))


def _named(data):
    return isinstance(data, dict) and isinstance(data.get('name'), str)


def _artist(data):
    return (_named(data) and (data.get('id') is None or _identity(data['id']))
            and _list(data, 'aliases', _named))


def _credit(data):
    if isinstance(data, str):
        return True  # Older responses can carry a bare join phrase.
    return (isinstance(data, dict) and _text(data.get('name'))
            and _text(data.get('joinphrase'))
            and (data.get('artist') is None or _artist(data['artist']))
            and (isinstance(data.get('name'), str) or isinstance(data.get('artist'), dict)))


def _tag(data):
    if not _named(data):
        return False
    count = data.get('count')
    if count is None or type(count) is int:
        return True
    if not isinstance(count, str):
        return False
    try:
        int(count)
        return True
    except ValueError:
        return False


def _release(data):
    return (isinstance(data, dict) and (data.get('id') is None or _identity(data['id']))
            and _text(data.get('date'))
            and (data.get('release-group') is None
                 or isinstance(data['release-group'], dict)
                 and _text(data['release-group'].get('first-release-date'))))


def _relation(data):
    return (isinstance(data, dict) and _text(data.get('type'))
            and (data.get('artist') is None or _artist(data['artist']))
            and _list(data, 'attributes', lambda value: isinstance(value, str))
            and (data.get('url') is None or isinstance(data['url'], dict)
                 and _text(data['url'].get('resource')))
            and (data.get('release') is None or isinstance(data['release'], dict)
                 and _identity(data['release'].get('id')) and _text(data['release'].get('title'))))


def _entity(data, kind, *, search=False):
    if kind == 'url':
        return (isinstance(data, dict) and _identity(data.get('id'))
                and isinstance(data.get('resource'), str)
                and _list(data, 'relations', _relation))
    if (not isinstance(data, dict) or not _identity(data.get('id'))
            or not isinstance(data.get('name' if kind == 'artist' else 'title'), str)):
        return False
    if kind == 'artist':
        return _artist(data) and all(_list(data, field, _tag) for field in ('genres', 'tags'))
    if kind == 'work':
        return (_list(data, 'aliases', _named) and _list(data, 'relations', _relation)
                and _list(data, 'iswcs', lambda value: isinstance(value, str)))
    if kind == 'release':
        return (_list(data, 'artist-credit', _credit) and _text(data.get('date'))
                and _list(data, 'relations', _relation)
                and _list(data, 'media', _medium)
                and _list(data, 'label-info', lambda item: isinstance(item, dict)
                          and (item.get('label') is None or _named(item['label'])))
                and all(_list(data, field, _tag) for field in ('genres', 'tags')))
    return (('artist-credit' in data and isinstance(data['artist-credit'], list) or not search)
            and _list(data, 'artist-credit', _credit)
            and _text(data.get('first-release-date'))
            and _list(data, 'releases', _release)
            and _list(data, 'isrcs', lambda value: isinstance(value, str))
            and all(_list(data, field, _tag) for field in ('genres', 'tags'))
            and _list(data, 'relations', _relation))


def _medium(data):
    if not isinstance(data, dict):
        return False
    if 'track-count' in data and (type(data['track-count']) is not int or data['track-count'] < 0):
        return False
    if isinstance(data.get('tracks'), list) and data.get('track-count') != len(data['tracks']):
        return False
    return _list(data, 'tracks', lambda row: isinstance(row, dict)
                 and _text(row.get('title')) and _list(row, 'artist-credit', _credit)
                 and (row.get('length') is None or type(row['length']) is int and row['length'] > 0)
                 and (row.get('recording') is None or _entity(row['recording'], 'recording')))


def _validate(path, data):
    if not isinstance(data, dict) or 'error' in data:
        raise ValueError('MusicBrainz response is not a successful object')
    kind, _, identity = path.partition('/')
    if identity or kind == 'url':
        # Merged MBIDs can resolve to the surviving entity's canonical ID.
        # Validate the envelope here; domain matching stays with the adapter.
        valid = _entity(data, kind)
    else:
        field = {'recording': 'recordings', 'artist': 'artists', 'release': 'releases', 'release-group': 'release-groups',
                 'work': 'works'}[kind]
        valid = isinstance(data.get(field), list) and all(
            _entity(row, kind, search=True) for row in data[field])
    if not valid:
        raise ValueError('MusicBrainz response has invalid ' + kind + ' metadata')


class MusicBrainzIAO(BaseIAO):
    """Own availability, pacing, transport, response sharing and retry admission."""

    provider_name = 'musicbrainz'
    min_interval = 1.1
    cache_size = CACHE_SIZE
    configured = True  # Public metadata access requires no credentials.

    def __init__(self, *, now_fn=time.time, monotonic_fn=time.monotonic, open_fn=None, pacer=None):
        super().__init__(now_fn=now_fn, monotonic_fn=monotonic_fn, open_fn=open_fn, pacer=pacer)
        self._foreground = ContextVar('musicbrainz_foreground', default=False)
        self._foreground_availability = Availability()

    @contextmanager
    def foreground(self, enabled=True):
        token = self._foreground.set(bool(enabled))
        try:
            yield self
        finally:
            self._foreground.reset(token)

    def availability(self):
        if self._foreground.get():
            with self._lock:
                return self._foreground_availability
        return super().availability()

    def recording_candidates(self, title, artist, *, album=None, duration_s=None):
        """Search the complete supplied description without erasing versions.

        Release and duration narrow the result pool before the vendor's limit.
        These are retrieval constraints; the shared matcher must still establish
        recording identity from the returned facts.
        """
        query = f'recording:"{lucene_escape(title)}"'
        if artist or album is not None or duration_s is not None:
            query += f' AND artist:"{lucene_escape(artist)}"'
        if album:
            query += f' AND release:"{lucene_escape(album)}"'
        if duration_s:
            length = round(duration_s * 1000)
            query += f' AND dur:[{max(0, length - 3000)} TO {length + 3000}]'
        return self.get('recording', {'query': query, 'fmt': 'json', 'limit': '25'}).get('recordings') or []

    def recording_details(self, reference):
        return self.get('recording/' + str(UUID(reference)), {'fmt': 'json',
            'inc': 'artist-credits+releases+genres+tags+work-rels+work-level-rels+artist-rels+recording-rels'})

    def artist_details(self, reference):
        return self.get('artist/' + str(UUID(reference)), {'fmt': 'json', 'inc': 'aliases+url-rels'})

    def linked_releases(self, url):
        """Use the external identifier directly, avoiding edition-name searches."""
        data = self.get('url', {'resource': url, 'inc': 'release-rels', 'fmt': 'json'})
        if data.get('resource') != url:
            raise ValueError('MusicBrainz returned a different external URL')
        return list(dict.fromkeys(relation['release']['id'] for relation in data.get('relations') or []
            if not relation.get('ended') and relation.get('release', {}).get('id')))

    def release_details(self, reference):
        return self.get('release/' + str(UUID(reference)), {'fmt': 'json',
            'inc': 'recordings+artist-credits+labels+url-rels+genres+tags'})

    @staticmethod
    def recording_facts(data):
        """Project vendor recording fields for the shared matching functions.

        The reference remains a provider lead. Only domain comparison can decide
        whether these facts corroborate a particular Spotify or YouTube source.
        """
        credits = [credit for credit in data.get('artist-credit') or [] if isinstance(credit, dict)]
        artists = [{'id': (credit.get('artist') or {}).get('id'),
                    'name': credit.get('name') or (credit.get('artist') or {}).get('name'),
                    'canonical_name': (credit.get('artist') or {}).get('name')}
                   for credit in credits]
        identifiers = [artist['id'] for artist in artists if artist['id']]
        result = described({'title': data.get('title'),
                            'disambiguation': data.get('disambiguation') or ''})
        note = described({'title': '', 'disambiguation': data.get('disambiguation') or ''})
        return {'id': data.get('id'), 'title': result['title'],
                'version': result.get('version', ''), 'artists': artists,
                # Keep both statements when a title and its disambiguation
                # name versions. Projection must not silently prefer one and
                # conceal a conflicting live/remix description from matching.
                'versions': tuple(dict.fromkeys(value for value in (
                    result.get('version'), note.get('version')) if value)),
                'performer_ids': identifiers if len(identifiers) == len(artists) else [],
                'duration_s': data['length'] / 1000 if type(data.get('length')) is int else None,
                'releases': tuple({'id': release.get('id'), 'title': release.get('title')}
                                  for release in data.get('releases') or []),
                'genres': tuple(tag['name'] for field in ('genres', 'tags')
                                for tag in data.get(field) or [] if tag.get('name'))}

    @staticmethod
    def artist_facts(data):
        return {'id': data.get('id'), 'name': data.get('name'),
                'aliases': tuple(alias['name'] for alias in data.get('aliases') or [] if alias.get('name'))}

    @classmethod
    def release_facts(cls, data):
        """Project labels and only complete, measured, ordered release contents."""
        tracks = []
        media = data.get('media')
        complete = isinstance(media, list) and bool(media)
        if data.get('medium-count') is not None and data['medium-count'] != len(media or []):
            complete = False
        for medium in media or []:
            rows = medium.get('tracks')
            if not rows or medium.get('track-count') != len(rows):
                complete = False
            for row in rows or []:
                recording = row.get('recording') or {}
                facts = cls.recording_facts({**recording,
                    'title': row.get('title') or recording.get('title'),
                    'artist-credit': row.get('artist-credit') or recording.get('artist-credit') or
                                     data.get('artist-credit'),
                    'length': row.get('length') or recording.get('length')})
                if not facts['title'] or not facts['artists'] or not facts['duration_s']:
                    complete = False
                tracks.append(facts)
        return {'id': data.get('id'), 'title': data.get('title'),
                'tracks': tracks if complete else None,
                'labels': tuple(item['label']['name'] for item in data.get('label-info') or []
                                if (item.get('label') or {}).get('name')),
                'genres': tuple(tag['name'] for field in ('genres', 'tags')
                                for tag in data.get(field) or [] if tag.get('name'))}

    def _deferred(self, availability, *, outage=True):
        return self._unavailable_error(
            availability, outage=outage, deferred=True, fallback='MusicBrainz is backing off',
            record=net.record_probe_failure)

    @staticmethod
    def _useful(path, data):
        if path in ('recording', 'artist', 'release', 'release-group', 'work'):
            field = {'recording': 'recordings', 'artist': 'artists',
                     'release': 'releases', 'release-group': 'release-groups', 'work': 'works'}[path]
            return bool(data.get(field))
        if path.startswith('artist/'):
            return bool(data.get('aliases') or data.get('relations')) or any(
                tag.get('name') for field in ('genres', 'tags') for tag in data.get(field) or [])
        return bool(data)

    def get(self, path, params, *, timeout=TIMEOUT_S):
        kind, separator, identity = path.partition('/')
        if (kind not in ('recording', 'artist', 'release', 'release-group', 'work', 'url')
                or separator and not _identity(identity)):
            raise ValueError('Unsupported MusicBrainz endpoint')
        # The full request defines cache identity; matching happens on detached
        # responses, so a caller cannot mutate another caller's search evidence.
        key = (path, tuple(sorted(params.items())))
        started = self.monotonic()
        check_cancellable_work()
        with self._lock:
            check_cancellable_work()
            cached = self._cache.get(key)
            if cached and self.monotonic() < cached[1]:
                self._cache.move_to_end(key)
                _LOG.debug('MusicBrainz access endpoint=%s outcome=cache', path.split('/')[0])
                return deepcopy(cached[0])
        with self._inflight.key(self.provider_name):
            with self._lock:
                check_cancellable_work()
                cached = self._cache.get(key)
                if cached and self.monotonic() < cached[1]:
                    self._cache.move_to_end(key)
                    _LOG.debug('MusicBrainz access endpoint=%s outcome=cache', path.split('/')[0])
                    return deepcopy(cached[0])
                key_wait = self._waits.get(key, Availability())
            availability = self.availability()
            is_foreground = self._foreground.get()
            wait, outage = (availability, True) if is_foreground else max(
                ((availability, True), (key_wait, False)), key=lambda item: item[0].retry_at)
            if not wait.ready(self.now()):
                error = self._deferred(wait, outage=outage)
                if cached and cached[2]:
                    return deepcopy(cached[0])
                raise error
            self.pacer.wait()
            check_cancellable_work()
            # A different caller/process can establish a persisted wait while
            # this request is pacing. Recheck before touching the vendor.
            availability = self.availability()
            with self._lock:
                key_wait = self._waits.get(key, Availability())
            wait, outage = (availability, True) if is_foreground else max(
                ((availability, True), (key_wait, False)), key=lambda item: item[0].retry_at)
            if not wait.ready(self.now()):
                error = self._deferred(wait, outage=outage)
                if cached and cached[2]:
                    return deepcopy(cached[0])
                raise error
            request = urllib.request.Request(API + '/' + path + '?' + urllib.parse.urlencode(params),
                headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
            state = self._scope.get()
            try:
                _LOG.debug('MusicBrainz request endpoint=%s phase=start', path.split('/')[0])
                with (self.open or urllib.request.urlopen)(request, timeout=timeout) as response:
                    data = json.load(response)
                _validate(path, data)
            except (WorkClosing, WorkBudgetExceeded):
                raise
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
                    raise
                now = self.now()
                outage = net.provider_outage(exc)
                message = self._http_message('MusicBrainz', exc)
                if is_foreground:
                    hint = net.retry_after(exc, now)
                    retry_at = max(now + 10, min(hint, now + 30) if hint > now else now + 10)
                    with self._lock:
                        self._foreground_availability = Availability(retry_at, message)
                elif outage:
                    retry_at = self._handle_outage(net.retry_after(exc, now), message, now=now, state=state)
                else:
                    retry_at = now + 30
                    self._record_wait(key, Availability(retry_at, message), limit=CACHE_SIZE)
                error = self._unavailable_error(
                    Availability(retry_at, message), outage=outage, record=net.record_probe_failure)
                _LOG.info('MusicBrainz request endpoint=%s outcome=retry retry_at=%.3f '
                          'rate_zone=%s rate_who=%s elapsed=%.3f',
                          path.split('/')[0], retry_at,
                          _rate_limit_header(exc, 'X-RateLimit-Zone'),
                          _rate_limit_header(exc, 'X-RateLimit-Who'),
                          self.monotonic() - started)
                if cached and cached[2]:
                    return deepcopy(cached[0])
                raise error from exc
            if state:
                state.clear_integration_cooldown('musicbrainz', availability.retry_at)
            useful = self._useful(path, data)
            cached_value = deepcopy(data)
            with self._lock:
                if is_foreground:
                    self._foreground_availability = Availability()
                else:
                    self._failures = 0
                    self._availability = Availability()
                    self._waits.pop(key, None)
                self._cache[key] = (cached_value, self.monotonic() +
                                    (POSITIVE_TTL if useful else MISS_TTL), useful)
                self._cache.move_to_end(key)
                while len(self._cache) > CACHE_SIZE:
                    self._cache.popitem(last=False)
            _LOG.debug('MusicBrainz request endpoint=%s outcome=success elapsed=%.3f',
                       path.split('/')[0], self.monotonic() - started)
            return data
