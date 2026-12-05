"""Fetch attributable song-work evidence outside catalog transactions."""

import logging
import re
from urllib.error import HTTPError
from uuid import uuid4

from yt_playlist.core.accounts import catalog_client
from yt_playlist.providers import musicbrainz
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
from yt_playlist.util.matching import normalize
from yt_playlist.util.song_versions import song_title
from yt_playlist.repos.catalog_grooming import SONG_SOURCE_FIELDS
from yt_playlist.repos.metadata_observations import MetadataObservation, SubjectChanged


logger = logging.getLogger(__name__)


class _IncompleteYouTubeLookup(Exception):
    """A response could not be read, so it cannot replace earlier evidence."""


def run_one(store, now, *, clients=None):
    from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming

    unavailable = None
    try:
        worked = _run_work_one(store, now, clients=clients)
    except (IntegrationUnavailable, HTTPError) as error:
        unavailable, worked = error, False
    if clients is not None:
        connected = clients()
        try:
            worked = catalog_source_grooming.run_one(store, now, connected) or worked
        except (IntegrationUnavailable, HTTPError) as error:
            unavailable = unavailable or error
        try:
            worked = catalog_artist_grooming.run_one(store, now, connected) or worked
        except (IntegrationUnavailable, HTTPError) as error:
            unavailable = unavailable or error
    if unavailable is not None and not worked:
        raise unavailable
    return worked


def _run_work_one(store, now, *, clients=None):
    """Examine one recording, then atomically retain its result and cursor."""
    subject = store.tracks.next_catalog_work_subject(now)
    if subject is None:
        return False
    sources = subject['sources']
    if not sources or len(sources) > 4:
        store.tracks.finish_catalog_work_subject(subject, None, now)
        return True
    pending = None
    try:
        candidate, known_works = _album_work(store, sources)
    except (IntegrationUnavailable, HTTPError) as error:
        candidate, known_works, pending = None, None, error
    try:
        if clients is not None and (candidate is not None or known_works is not None or pending is not None):
            youtube = YouTubeMusicAccess.for_client(catalog_client(clients()))
            if youtube is None:
                # Confirmed work is complete without a catalog connection.
                # Missing work still needs its existing credit retry.
                if candidate is not None:
                    store.tracks.finish_catalog_work_subject(subject, candidate, now)
                else:
                    store.tracks.defer_catalog_work_subject(subject, now)
                return True
            writer_candidate = _writer_work(store, sources, youtube, now=now,
                lookup=candidate is None and known_works is not None)
            if candidate is None and writer_candidate is not None:
                candidate = writer_candidate if not known_works - {writer_candidate['work_reference']} else None
    except (_IncompleteYouTubeLookup, IntegrationUnavailable, HTTPError, SubjectChanged) as error:
        pending = pending or error
    if pending is not None:
        logger.warning('Composition lookup deferred for recording %s: %s: %s',
                       subject['recording_id'], type(pending).__name__,
                       str(pending).partition('\n')[0][:240])
        # An incomplete investigation says nothing about the song relationship.
        # Retain its proof and retry while later independent recordings proceed.
        if candidate is not None:
            store.tracks.finish_catalog_work_subject(subject, candidate, now)
        store.tracks.defer_catalog_work_subject(subject, now)
        return True
    store.tracks.finish_catalog_work_subject(subject, candidate, now)
    return True


def _album_work(store, sources):
    """Search recordings as leads to compositions, never as cloud identities."""
    candidates, complete = [], True
    references, looked_up = set(), {}
    for source in sources:
        # Stored enrichment IDs are search leads, never exact cloud identities.
        # Discover from the full source title and performing credit instead, and
        # keep release/duration corroboration before fetching work relationships.
        results = musicbrainz.recording_candidates(source['orig_title'], source['orig_artist'],
            album=source['album'], duration_s=source['duration_s'], store=store)
        results = {row['id']: row for row in results
                   if musicbrainz.album_recording_source(row, [source]) is not None}
        if len(results) > 4:
            return None, None
        if not results:
            complete = False
        for reference in sorted(results):
            if reference not in looked_up:
                try:
                    looked_up[reference] = musicbrainz.recording_details(reference, store=store)
                except HTTPError as error:
                    if error.code != 404:
                        raise
                    looked_up[reference] = {}
            candidate = musicbrainz.album_work_candidate(reference, looked_up[reference], [source])
            if candidate is None:
                # A partial/medley or conflicting work is contrary evidence;
                # an absent work relationship merely leaves this route empty.
                if any(row.get('type-id') == musicbrainz.PERFORMANCE_RELATION
                       for row in looked_up[reference].get('relations') or ()):
                    return None, None
                complete = False
                continue
            candidates.append(candidate)
            references.add(reference)
    works = {candidate['work_reference'] for candidate in candidates}
    if len(works) > 1:
        return None, None
    if not complete or not candidates:
        return None, works
    return ({**candidates[0], 'candidate_recording_references': sorted(references),
             'lookup': 'source-metadata', 'source_metadata': sources}, works)


def _youtube_lookup(method, video):
    """Distinguish a completed absence from an unreadable provider response."""
    try:
        response = method(video)
    except HTTPError as error:
        if error.code != 404:
            raise
        return None
    except (KeyError, IndexError, TypeError, ValueError) as error:
        reason = str(error).partition('\n')[0][:240]
        raise _IncompleteYouTubeLookup(
            f'Cannot parse response for {video}: {type(error).__name__}: {reason}') from error
    if not isinstance(response, dict):
        raise _IncompleteYouTubeLookup(f'Invalid response for {video}')
    return response


def _credit_names(credits, section):
    if section not in credits:
        return []
    value = credits[section]
    names = value.get('data') if isinstance(value, dict) else None
    if not isinstance(names, list) or not all(isinstance(name, str) and name.strip() for name in names):
        raise _IncompleteYouTubeLookup(f'Invalid {section} credit section')
    return sorted(set(names))


def _writer_names(names):
    """Read joined person credits without treating a band such as AC/DC as two writers."""
    writers = []
    for name in names:
        parts = re.split(r'\s*/\s*', name)
        if len(parts) > 1 and all('.' in part or ' ' in part.strip() for part in parts):
            writers.extend(parts)
        else:
            writers.append(name)
    return sorted({normalize(name) for name in writers if normalize(name)})


def _retain_song_credit(store, source, performers, support, now):
    """Retain exact-video proof through the existing native metadata path."""
    proof = None
    if support and performers['identities'] and {
            normalize(member['credit']) for member in performers['members']} == {
            normalize(name) for name in support['performers']}:
        proof = {**support, 'supplied_writers': support['writers'], 'writers': _writer_names(support['writers']),
                 'performing_artists': list(performers['identities']),
                 'source_metadata': {field: source[field] for field in SONG_SOURCE_FIELDS}}
    entry, video = performers['source_id'], source['video_id']
    previous = store.enrichment_state.source_observation(entry, 'youtube', 'item', video, 'song_credits')
    if previous == proof:
        return
    store.enrichment_state.record_metadata_observations(entry, 'youtube', [MetadataObservation(
        'song_credits', proof, 'item', video, 'reported', source_path='get_song_credits')],
        run_id=uuid4().hex, now=now, expected_recording_id=performers['recording_id'])
    store.tracks.revisit_catalog_song(performers['recording_id'], source['orig_title'])


def _writer_work(store, sources, youtube, *, now, lookup=True):
    """Use explicit writer credits from the exact official video.

    Retain attributable credits independently of the optional MusicBrainz lookup.
    A performer name cannot stand in for a songwriter. A MusicBrainz work must
    account for every supplied writer. Named parts and medleys keep their
    qualifiers; neither this evidence nor a work ID identifies the recording.
    """
    candidates, supports = [], []
    for source in sources:
        video = source['video_id']
        performers = store.tracks.catalog_song_performers(video)
        if performers is None:
            raise SubjectChanged('Song credit source was removed during lookup')
        response = _youtube_lookup(youtube.get_song, video)
        if response is None:
            _retain_song_credit(store, source, performers, None, now)
            return None
        details = response.get('videoDetails')
        if not isinstance(details, dict) or not all(
                isinstance(details.get(field), str) and details[field].strip()
                for field in ('videoId', 'channelId', 'musicVideoType', 'title')):
            raise _IncompleteYouTubeLookup(f'Invalid video details for {video}')
        length = details.get('lengthSeconds')
        if not isinstance(length, (str, int)) or isinstance(length, bool):
            raise _IncompleteYouTubeLookup(f'Invalid video duration for {video}')
        try:
            duration = int(length)
        except ValueError as error:
            raise _IncompleteYouTubeLookup(f'Invalid video duration for {video}') from error
        if duration <= 0:
            raise _IncompleteYouTubeLookup(f'Invalid video duration for {video}')
        if (details.get('videoId') != video or details.get('channelId') != source['artist_browse_id']
                or details.get('musicVideoType') != 'MUSIC_VIDEO_TYPE_ATV'
                or abs(duration - source['duration_s']) > 3
                or details['title'].strip().casefold() != source['orig_title'].strip().casefold()):
            _retain_song_credit(store, source, performers, None, now)
            return None
        credits = _youtube_lookup(youtube.get_song_credits, video)
        if credits is None:
            _retain_song_credit(store, source, performers, None, now)
            return None
        writers, performed_by = _credit_names(credits, 'written_by'), _credit_names(credits, 'performed_by')
        support = dict(video_id=video, title=details['title'], duration_s=duration,
                       channel_id=details['channelId'], writers=writers, performers=performed_by,
                       suppliers=_credit_names(credits, 'music_metadata_provided_by')) if writers else None
        _retain_song_credit(store, source, performers, support, now)
        if not lookup:
            continue  # Completed YouTube proof does not depend on a MusicBrainz lookup.
        if not writers or normalize(source['orig_artist']) not in {normalize(name) for name in performed_by}:
            return None
        title = song_title(source['orig_title'])[0]
        results = musicbrainz.work_candidates(title, writers, store=store)
        # Search matches are only leads. Verify the title and writing relations
        # again on each detailed work; ambiguity never chooses the first hit.
        results = {row['id']: row for row in results if musicbrainz.writer_work_candidate(
            row['id'], row, title, writers) is not None}
        if not results or len(results) > 4:
            return None
        works = {}
        for reference in sorted(results):
            try:
                payload = musicbrainz.work_details(reference, store=store)
            except HTTPError as error:
                if error.code != 404:
                    raise
                payload = {}
            if candidate := musicbrainz.writer_work_candidate(reference, payload, title, writers):
                works[reference] = candidate
        if len(works) != 1:
            return None
        candidates.append(next(iter(works.values())))
        supports.append(support)
    if not candidates or len({candidate['work_reference'] for candidate in candidates}) != 1:
        return None
    return {**candidates[0], 'lookup': 'source-writer-credits', 'source_metadata': sources,
            'support': supports}
