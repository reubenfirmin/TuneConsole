"""Paced, keyless song lookups in Apple's US iTunes storefront."""
import json
import re
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import urlencode

from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing, check_cancellable_work
from yt_playlist.egress import ITUNES_SEARCH_URL as SEARCH_URL
from yt_playlist.integrations.base import Availability, BaseIAO, IntegrationUnavailable
from yt_playlist.integrations.retry_bookkeeping import bounded_put, retry_deadline
from yt_playlist.util import net
from yt_playlist.util.matching import (
    artist_matches, lookup_title, normalize, primary_artist, recording_duration_matches, recording_title,
)

STOREFRONT = 'US'
RESULT_LIMIT = 20
TIMEOUT_S = 8
MIN_INTERVAL = 3.2  # Apple documents approximately 20 requests per minute.
MAX_RESPONSE_BYTES = 128 * 1024
CACHE_SIZE = 512
_COLLECTION_VERSION = re.compile(
    r'\b(?:live|remixes|karaoke|cover versions)\b'
    r'|[\[(]\s*(?:live|remix|cover)\b', re.I)


@dataclass(frozen=True)
class Song:
    id: int
    title: str
    artist: str
    collection: str
    duration: float | None
    genre: str
    art: str | None = None


def _artwork_url(row):
    raw = row.get('artworkUrl100')
    if not isinstance(raw, str) or not raw.startswith('https://'):
        return None
    return re.sub(r'/100x100bb(?=\.[a-zA-Z]+$)', '/500x500bb', raw)


def _songs(response):
    body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise ValueError('iTunes Search response exceeds size limit')
    data = json.loads(body)
    results = data.get('results') if isinstance(data, dict) else None
    if not isinstance(results, list) or len(results) > RESULT_LIMIT:
        raise ValueError('iTunes Search response has no valid result list')
    songs = []
    for row in results:
        if not isinstance(row, dict) or not isinstance(row.get('kind'), str):
            raise ValueError('iTunes Search response has an invalid result')
        if row['kind'] != 'song':
            continue
        track_id = row.get('trackId')
        title, artist = row.get('trackName'), row.get('artistName')
        collection, genre = row.get('collectionName', ''), row.get('primaryGenreName', '')
        millis = row.get('trackTimeMillis')
        if (type(track_id) is not int or track_id <= 0 or not isinstance(title, str) or not title.strip()
                or not isinstance(artist, str) or not artist.strip()
                or not isinstance(collection, str) or not isinstance(genre, str)
                or millis is not None and (type(millis) is not int or not 0 <= millis < 2 ** 53)):
            raise ValueError('iTunes Search response has an invalid song')
        songs.append(Song(track_id, title, artist, collection, millis / 1000 if millis else None, genre,
                          art=_artwork_url(row)))
    return tuple(songs)


class ITunesIAO(BaseIAO):
    provider_name = 'itunes'
    min_interval = MIN_INTERVAL
    cache_size = CACHE_SIZE

    def tripped(self):
        with self._lock:
            return not self._availability.ready(self.now())

    def _match_songs(self, songs, title, artist, *, album=None, duration=None, allow_stripped_feat=False):
        wanted_titles = {recording_title(title)}
        if allow_stripped_feat:
            stripped = recording_title(lookup_title(title, strip_feat=True))
            if stripped:
                wanted_titles.add(stripped)
        matches = {}
        for song in songs:
            song_title = recording_title(song.title)
            if (song_title not in wanted_titles
                    or not artist_matches(artist, (song.artist,))
                    or not recording_duration_matches(duration, song.duration)):
                continue
            version = _COLLECTION_VERSION.search(song.collection)
            if not version or f' {recording_title(version[0])} ' in f' {song_title} ':
                matches[song.id] = song
        matches = list(matches.values())
        if len(matches) > 1 and album:
            album_key = recording_title(album)
            matches = [song for song in matches if recording_title(song.collection) == album_key]
        if len(matches) == 1:
            return matches[0]
        return matches

    def lookup(self, title, artist, *, album=None, duration=None, state=None):
        """Match this recording, using its release to separate catalog editions."""
        query_title = lookup_title(title)
        wanted_title, wanted_artist = recording_title(query_title), normalize(artist)
        if not wanted_title or not wanted_artist:
            return None
        matches = self._match_songs(self.search(query_title, artist, state=state),
                                    query_title, artist, album=album, duration=duration)
        if isinstance(matches, Song):
            return matches
        if not matches:
            fallback_title = lookup_title(title, strip_feat=True)
            fallback_artist = primary_artist(artist)
            if fallback_title != query_title or fallback_artist != artist.strip():
                matches = self._match_songs(
                    self.search(fallback_title, fallback_artist, state=state),
                    query_title, artist, album=album, duration=duration, allow_stripped_feat=True)
                if isinstance(matches, Song):
                    return matches
        # Storefront duplicates can identify the same recording on the same
        # release. Their unanimous genre is still one unambiguous answer.
        if (duration and matches and all(song.collection for song in matches)
                and len({recording_title(song.collection) for song in matches}) == 1
                and len({song.genre for song in matches}) == 1):
            return min(matches, key=lambda song: song.id)
        return None

    def search(self, title, artist, *, state=None):
        key = (title, artist)
        check_cancellable_work()
        with self._lock:
            check_cancellable_work()
            if cached := self._cache.get(key):
                songs, expires = cached
                if expires > self.monotonic():
                    self._cache.move_to_end(key)
                    return songs
            admitted = self._availability
            if state is not None and (saved := state.integration_cooldown('itunes')):
                admitted = max(admitted, Availability(saved['retry_at'], saved['error']),
                               key=lambda wait: wait.retry_at)
            wait = max((admitted, self._waits.get(key, Availability())),
                       key=lambda candidate: candidate.retry_at)
            if not wait.ready(self.now()):
                raise IntegrationUnavailable('itunes', wait.error, wait.retry_at,
                                             outage=wait is admitted)
            return self._request(key, state, admitted)

    def _request(self, key, state, admitted):
        title, artist = key
        self.pacer.wait()
        check_cancellable_work()
        query = urlencode({'term': f'{artist} {title}', 'country': STOREFRONT, 'media': 'music',
                           'entity': 'song', 'limit': RESULT_LIMIT})
        request = urllib.request.Request(f'{SEARCH_URL}?{query}',
                                         headers={'Accept': 'application/json', 'User-Agent': 'TuneConsole'})
        try:
            with (self.open or urllib.request.urlopen)(request, timeout=TIMEOUT_S) as response:
                songs = _songs(response)
        except (WorkClosing, WorkBudgetExceeded):
            raise
        except Exception as error:
            if isinstance(error, urllib.error.HTTPError):
                error.close()
            raise self._retry(key, error, state) from error
        self._availability = Availability()
        self._failures = 0
        if state is not None and admitted.retry_at:
            state.clear_integration_cooldown('itunes', admitted.retry_at)
        self._waits.pop(key, None)
        bounded_put(self._cache, key, (songs, self.monotonic() + (86400 if songs else 3600)), CACHE_SIZE)
        return songs

    def _retry(self, key, error, state):
        now = self.now()
        outage = net.provider_outage(error)
        message = self._http_message('iTunes Search', error)
        if outage:
            retry_at = self._handle_outage(net.retry_after(error, now), message, now=now, state=state)
        else:
            retry_at = retry_deadline(error, now)
            bounded_put(self._waits, key, Availability(retry_at, message), CACHE_SIZE)
        return IntegrationUnavailable('itunes', message, retry_at, outage=outage)
