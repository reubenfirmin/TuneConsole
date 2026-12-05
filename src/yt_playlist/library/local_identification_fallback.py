"""Resolve local names through MusicBrainz, with YouTube metadata as a fallback.

Catalog YouTube sources are listening references. Never download their audio or borrow
their fingerprint results to identify a local file.
"""
import logging
import math
from copy import deepcopy

from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.library import local_filename_formats, local_identification
from yt_playlist.library.local_audio_files import LOOKUP_RETRY_SECONDS
from yt_playlist.providers import musicbrainz
from yt_playlist.util.music_catalog import song
from yt_playlist.util.matching import recording_title
from yt_playlist.util.recording_names import described, full_title, title_parts
from yt_playlist.core import recording_matching
from yt_playlist.controllers.recording_matching import RecordingMatcher


logger = logging.getLogger(__name__)
MATCHER_VERSION = 'musicbrainz-local-metadata-v2'


def names(row, *, settings=None):
    if local_filename_formats.tagged(row):
        return [local_filename_formats.embedded_names(row)]
    patterns = local_filename_formats.enabled(local_filename_formats.load(settings))
    return local_filename_formats.options(row, patterns)


def pending(evidence, *, settings=None):
    progress = evidence.get('fallback', {})
    patterns = local_filename_formats.enabled(local_filename_formats.load(settings))
    return (progress.get('matcher') != MATCHER_VERSION or not progress.get('complete')
            or progress.get('filename_formats') != patterns)


def _agrees(recording, option):
    title = full_title(option)
    candidate_title = full_title(described(recording)) if title_parts(option)[1] else recording.get('title') or ''
    return (local_identification._filename_title_matches(title, candidate_title)
            and local_identification.featured_credits_match(title, {
                'title': recording.get('title'), 'artist': local_identification._artist(recording)})
            and (not option.get('artist') or musicbrainz.matches_recording(
                {**recording, 'title': title}, title, option['artist'])))


def metadata_match(row, *, store, options=None, progress=None):
    """Accept a unique verified name match; an upload is only a search hint."""
    options = names(row, settings=getattr(store, 'settings', None)) if options is None else options
    progress = {} if progress is None else progress
    reference = row.get('recording_tag')
    rejected = row.get('rejected_recordings', ())
    if reference:
        candidates = [{'id': reference}]
    else:
        searches = progress.setdefault('searches', [])
        candidates = []
        for option in options:
            title, artist = full_title(option), option.get('artist')
            if not title or not artist:
                continue
            saved = next((item for item in searches if (item['title'], item['artist']) == (title, artist)), None)
            if saved is None:
                saved = {'title': title, 'artist': artist,
                         'candidates': musicbrainz.recording_candidates(title, artist, store=store)}
                searches.append(saved)
            candidates.extend(candidate for candidate in saved['candidates']
                              if _agrees(candidate, option)
                              and local_identification._near_duration(candidate, row['duration']))
        if row.get('album') and len({candidate.get('id') for candidate in candidates}) > 1:
            album = musicbrainz.normalize(row['album'])
            candidates = [candidate for candidate in candidates if any(
                musicbrainz.normalize(release.get('title')) == album
                for release in candidate.get('releases', ()))]
    references = {musicbrainz.recording_id_from_reference(candidate.get('id')) for candidate in candidates}
    references.discard(None)
    references.difference_update(rejected)
    if len(references) != 1:
        return None
    match, _ = local_identification._verified_recording(references.pop(), row, store=store)
    if match:
        recording = {**match, 'artist-credit': match.get('artist_credit') or [{'name': match['artist']}]}
        agreeing = [option for option in options if option.get('title') and _agrees(recording, option)]
        if local_filename_formats.tagged(row):
            agreeing = [option for option in agreeing
                        if recording_title(option['title']) == recording_title(match['title'])]
        if agreeing or (reference and not any(option.get('title') or option.get('artist') for option in options)):
            return {**match, 'verified': True, 'matcher': MATCHER_VERSION,
                    'metadata_basis': agreeing}
    return None


def youtube_names(client, row, options, progress):
    """Find attributable names only; never adopt an upload's catalog MBID."""
    searches = progress.setdefault('youtube_searches', [])
    class LocalSearch(RecordingMatcher):
        def search(self, client, query, kind):
            saved = next((item for item in searches
                          if (item['query'], item['kind']) == (query, kind)), None)
            if saved is None:
                options = {'ignore_spelling': True} if query.startswith('"') else {}
                results = client.search(query, filter=kind, **options) or []
                saved = {'query': query, 'kind': kind, 'candidates': (
                    results if kind == 'albums' else
                    [item for result in results if (item := song(result))])}
                searches.append(saved)
            return (saved['candidates'] if kind == 'albums' else
                    [recording_matching.youtube_row(item) for item in saved['candidates']])
    matcher = LocalSearch()
    hints = {}
    # Keep artist-bearing interpretations when the filename supplies one. A
    # title-only interpretation must not erase a conflicting artist prefix.
    queries = [option for option in options if option.get('artist')] or options
    for option in queries:
        for results, error in matcher.retrieve({**option, 'album': row.get('album')}, client):
            if error is not None:
                raise error
            for result in results:
                candidate = song(result)
                if not candidate or not candidate['artist']:
                    continue
                candidate.update({key: result[key] for key in ('provider_title', 'provider_artists', 'metadata_basis',
                                                              'uploaders', 'unclassified_credits')
                                  if key in result})
                wanted = {**option, 'duration': row['duration'],
                          'artist': option.get('artist') or candidate['artist']}
                if recording_matching.agrees(wanted, candidate, require_duration=True):
                    hints[candidate['video_id']] = candidate
    progress['youtube_hints'] = list(hints.values())
    return [{'title': item['title'], 'artist': credit['name']}
            for item in hints.values() for credit in item.get('credits') or [{'name': item['artist']}]
            if credit.get('name')]


def resolve(music, row, evidence):
    """Resume the metadata lookup without requesting any YouTube audio."""
    progress = deepcopy(evidence.get('fallback', {}))
    settings = getattr(music.store, 'settings', None)
    patterns = local_filename_formats.enabled(local_filename_formats.load(settings))
    if (progress.get('matcher') != MATCHER_VERSION or progress.get('filename_formats') != patterns):
        progress = {'matcher': MATCHER_VERSION, 'filename_formats': patterns}
    if progress.get('complete'):
        return {'identity_evidence': evidence}
    progress.pop('retry_at', None)
    progress.pop('waiting_for_youtube', None)
    result = {'identity_evidence': {**evidence, 'fallback': progress}}
    try:
        if not progress.get('metadata_checked'):
            match = metadata_match(row, store=music.store, progress=progress)
            progress['metadata_checked'] = True
            if match:
                result['identification'] = match
                result['identity_evidence']['reason'] = 'identified'
        if (not result.get('identification') and not progress.get('youtube_checked')
                and names(row, settings=settings)):
            client = music.youtube() if hasattr(music, 'youtube') else None
            if client is None:
                progress.update(complete=False, waiting_for_youtube=True)
                return result
            options = youtube_names(client, row, names(row, settings=settings), progress)
            match = metadata_match(row, store=music.store, options=options, progress=progress)
            progress['youtube_checked'] = True
            if match:
                result['identification'] = {**match, 'metadata_basis': progress['youtube_hints']}
                result['identity_evidence']['reason'] = 'identified'
        progress['complete'] = True
    except IntegrationUnavailable as error:
        retry = error.retry_at if isinstance(error.retry_at, (int, float)) and math.isfinite(error.retry_at) else 0
        progress.update(complete=False, retry_at=max(music.now() + LOOKUP_RETRY_SECONDS, retry))
        logger.info('Local identification fallback deferred: %s', error)
    return result
