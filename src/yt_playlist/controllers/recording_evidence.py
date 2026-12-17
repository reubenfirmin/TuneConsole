"""Acquire narrowly requested matching facts through the ordinary provider owner."""
from copy import copy
from dataclasses import dataclass
import logging
import urllib.error

from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing
from yt_playlist.core.recording_evidence import RecordingProof, annotations_supported, recording_supports
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.providers import musicbrainz
from yt_playlist.integrations.musicbrainz import MusicBrainzIAO


logger = logging.getLogger(__name__)


def lookup_failure(error, message):
    """Raise a fresh exception at each caller without extending a cached traceback."""
    if error is None:
        return ValueError(message)
    try:
        fresh = copy(error)
    except Exception:
        return ValueError(message)
    return fresh if fresh is not error else ValueError(message)


@dataclass(frozen=True)
class LookupResult:
    status: str
    value: object = None
    error: Exception | None = None


class MatchingEvidence:
    """An operation shares distinct facts; provider adapters own network caches.

    Keep completed responses, including confirmed misses. Deferred responses are
    shared only within one acquisition pass, so a later attempt can recover. No
    catalog changes or provider mutations occur during these investigations.
    """
    def __init__(self, metadata=musicbrainz):
        self.metadata = metadata
        self.recordings, self.artists, self.releases, self.searches = {}, {}, {}, {}
        self.release_links = {}
        self.proofs = {}
        self._cooldown_error = None

    def _read(self, cache, key, fetch, *, identity=None, project=None):
        if key in cache:
            return cache[key]
        if self._cooldown_error is not None:
            return LookupResult('deferred', error=self._cooldown_error)
        try:
            value = fetch()
            if identity is not None and (not isinstance(value, dict) or value.get('id') != identity):
                raise ValueError('Metadata provider returned a different entity')
            if identity is None and not isinstance(value, list):
                raise ValueError('Metadata provider returned an invalid search')
            if project is not None:
                value = project(value)
            result = LookupResult('found' if value else 'not_found', value)
        except (WorkClosing, WorkBudgetExceeded):
            raise
        except Exception as error:
            if isinstance(error, urllib.error.HTTPError) and error.code == 404:
                result = LookupResult('not_found')
            else:
                if isinstance(error, IntegrationUnavailable) and getattr(error, 'outage', True):
                    self._cooldown_error = error
                logger.info('Recording evidence lookup deferred: %s', type(error).__name__)
                return LookupResult('deferred', error=error)
        cache[key] = result
        return result

    def resolve_artist_identity(self, reference):
        return self._read(self.artists, reference,
                          lambda: self.metadata.artist_details(reference), identity=reference,
                          project=MusicBrainzIAO.artist_facts)

    def resolve_release_contents(self, reference):
        return self._read(self.releases, reference,
                          lambda: self.metadata.release_details(reference), identity=reference,
                          project=MusicBrainzIAO.release_facts)

    def resolve_linked_releases(self, url):
        return self._read(self.release_links, url, lambda: self.metadata.linked_releases(url))

    def resolve_recording_metadata(self, query):
        if query.reference:
            result = self._read(self.recordings, query.reference,
                lambda: self.metadata.recording_details(query.reference), identity=query.reference,
                project=MusicBrainzIAO.recording_facts)
            return LookupResult(result.status, (result.value,) if result.value else (), result.error)
        result = self._read(self.searches, query, lambda: self.metadata.recording_candidates(
            query.title, query.artist, album=query.album or None, duration_s=query.duration_s),
            project=lambda rows: [MusicBrainzIAO.recording_facts(row) for row in rows])
        if result.status != 'found':
            return result
        subject = dict(title=query.title, artist=query.artist, album=query.album,
                       duration_s=query.duration_s)
        # Check the lead before expanding it. Search responses already contain
        # measured length, full credits and releases; most unrelated hits need
        # no detail request at all.
        leads = [lead for lead in result.value if isinstance(lead, dict)
                 and recording_supports(subject, lead)]
        records, failures = [], []
        for lead in leads:
            reference = lead.get('id')
            if not reference:
                continue
            detail = self._read(self.recordings, reference,
                lambda: self.metadata.recording_details(reference), identity=reference,
                project=MusicBrainzIAO.recording_facts)
            if detail.status == 'found' and recording_supports(subject, detail.value):
                records.append(detail.value)
            elif detail.status == 'deferred':
                failures.append(detail.error)
        return LookupResult('deferred' if failures else 'found' if records else 'not_found',
                            tuple(records), failures[0] if failures else None)

    def acquire(self, requests):
        """Acquire the three explicit fact families, once per distinct subject."""
        artists, releases = {}, {}
        for request in requests:
            result = self.resolve_recording_metadata(request.query)
            proof = RecordingProof(recordings=tuple(result.value or ()),
                                   deferred=result.status == 'deferred', error=result.error)
            for payload in proof.recordings:
                if request.aliases:
                    for artist in payload.get('artists') or []:
                        reference = artist.get('id')
                        if reference:
                            if reference not in artists:
                                artists[reference] = self.resolve_artist_identity(reference)
                            found = artists[reference]
                            if found.status == 'found':
                                proof.artists[reference] = found.value
                            proof.deferred |= found.status == 'deferred'
                            proof.error = proof.error or found.error
                if request.decorations:
                    for release in payload.get('releases') or []:
                        if annotations_supported(request.decorations, payload, proof.releases):
                            break
                        reference = release.get('id')
                        if reference:
                            if reference not in releases:
                                releases[reference] = self.resolve_release_contents(reference)
                            found = releases[reference]
                            if found.status == 'found':
                                proof.releases[reference] = found.value
                            proof.deferred |= found.status == 'deferred'
                            proof.error = proof.error or found.error
            self.proofs[request.query] = proof
        return self.proofs
