"""Fetch attributable song-work evidence outside catalog transactions."""

import logging
import re
from time import monotonic
from urllib.error import HTTPError
from uuid import uuid4

from yt_playlist.controllers.youtube.accounts import account_access, catalog_client
from yt_playlist.core.activity import check_stopping
from yt_playlist.core.worker_coordinator import checkpoint
from yt_playlist.providers import musicbrainz
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.util.matching import normalize
from yt_playlist.util.song_versions import song_title
from yt_playlist.repos.catalog_grooming import SONG_SOURCE_FIELDS, WORK_REVISIT_SECONDS
from yt_playlist.repos.metadata_observations import MetadataObservation, SubjectChanged


logger = logging.getLogger(__name__)
CREDIT_TURN_SECONDS = 5


class _IncompleteYouTubeLookup(Exception):
    """A response could not be read, so it cannot replace earlier evidence."""


class _DisconnectedYouTube(Exception):
    """No catalog YouTube client is currently connected."""


def run_one(store, now, *, clients=None):
    from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming

    unavailable = None
    worked = False
    connected = clients() if clients is not None else None
    if connected is not None:
        try:
            worked = _run_credits_turn(store, now, connected) or worked
        except (IntegrationUnavailable, HTTPError) as error:
            unavailable = unavailable or error
    try:
        worked = _run_work_one(store, now, clients=clients) or worked
    except (IntegrationUnavailable, HTTPError) as error:
        unavailable = unavailable or error
    if connected is not None:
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


def _run_credits_turn(store, now, connected):
    """Capture YouTube songwriter credits independently of MusicBrainz availability."""
    youtube = account_access(catalog_client(connected))
    if youtube is None:
        return False
    deadline = monotonic() + CREDIT_TURN_SECONDS
    worked, failures = False, []
    try:
        while _run_credits_one(store, now, youtube, failures=failures):
            worked = True
            # Stop starting further captures this turn after a failed lookup so a transient
            # YouTube burst does not defer dozens of recordings in one 5-second loop.
            if failures or monotonic() >= deadline:
                break
            check_stopping()
            checkpoint()
    except (IntegrationUnavailable, HTTPError) as error:
        if not worked:
            raise
        logger.debug('YouTube song credit sweep paused after completed captures: %s', error)
    return worked


def _run_credits_one(store, now, youtube, *, failures=None):
    """Capture exact-video songwriter credits for one eligible official recording."""
    subject = store.tracks.next_catalog_credit_subject(now)
    if subject is None:
        return False
    sources = subject['sources']
    official_sources = [source for source in sources
                        if source['video_type'] == 'MUSIC_VIDEO_TYPE_ATV']
    if not official_sources or len(sources) > 4:
        store.tracks.finish_catalog_credit_subject(subject, now)
        return True
    try:
        for source in official_sources:
            _fetch_source_credits(store, source, youtube, now=now)
    except IntegrationUnavailable as error:
        if error.outage:
            raise
        if failures is not None:
            failures.append(error)
        logger.warning('Songwriter credit lookup deferred for recording %s: %s: %s',
                       subject['recording_id'], type(error).__name__,
                       str(error).partition('\n')[0][:240])
        store.tracks.defer_catalog_credit_subject(subject, now)
        return True
    except (_IncompleteYouTubeLookup, HTTPError, SubjectChanged) as error:
        if failures is not None:
            failures.append(error)
        logger.warning('Songwriter credit lookup deferred for recording %s: %s: %s',
                       subject['recording_id'], type(error).__name__,
                       str(error).partition('\n')[0][:240])
        store.tracks.defer_catalog_credit_subject(subject, now)
        return True
    store.tracks.finish_catalog_credit_subject(subject, now)
    return True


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
        candidate, known_works, pending = _album_work(store, subject, now)
    except (IntegrationUnavailable, HTTPError, SubjectChanged) as error:
        candidate, known_works, pending = None, None, error
    if candidate is None and isinstance(pending, IntegrationUnavailable) and pending.outage:
        # Host-wide MusicBrainz outages pause the work cursor in place rather than
        # pushing every recording into retries. Independent YouTube sweeps keep running.
        raise pending
    try:
        official_sources = [source for source in sources
                            if source['video_type'] == 'MUSIC_VIDEO_TYPE_ATV']
        if candidate is None and known_works is not None and official_sources and official_sources == sources:
            if store.tracks.catalog_credit_retry_pending(subject['recording_id'], now):
                store.tracks.defer_catalog_work_subject(subject, now)
                return True
            writer_candidate = _writer_work(store, official_sources, clients=clients, now=now)
            if writer_candidate is not None:
                candidate = writer_candidate if not known_works - {writer_candidate['work_reference']} else None
    except _DisconnectedYouTube:
        store.tracks.defer_catalog_work_subject(subject, now)
        return True
    except (_IncompleteYouTubeLookup, IntegrationUnavailable, HTTPError, SubjectChanged) as error:
        pending = pending or error
    if pending is not None:
        # Writer lookup uses both providers. Only MusicBrainz being down blocks later work searches.
        if (candidate is None and isinstance(pending, IntegrationUnavailable)
                and pending.outage and pending.provider == 'musicbrainz'):
            raise pending
        if isinstance(pending, IntegrationUnavailable) and pending.deferred:
            logger.debug('Composition lookup deferred for recording %s: %s: %s',
                         subject['recording_id'], type(pending).__name__,
                         str(pending).partition('\n')[0][:240])
        else:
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


def _album_work(store, subject, now):
    """Reuse enrichment evidence, then investigate leads without merging recordings."""
    sources = subject['sources']
    retained = {payload['id']: payload for payload in
                store.tracks.catalog_work_recordings(subject['recording_id']) if payload.get('id')}
    fetched, candidates, references = {}, [], set()
    complete, contrary, pending = True, False, None

    def fetch(reference):
        nonlocal pending
        if (reference in retained and {'length', 'releases'} <= retained[reference].keys()
                and musicbrainz.work_candidate(reference, retained[reference]) is not None):
            return retained[reference]
        if reference not in fetched:
            try:
                fetched[reference] = musicbrainz.recording_details(reference, store=store)
            except (HTTPError, IntegrationUnavailable) as error:
                if not isinstance(error, HTTPError) or error.code != 404:
                    pending = pending or error
                fetched[reference] = {}
        return fetched[reference]

    def consider(payload, source, found):
        nonlocal contrary
        if musicbrainz.album_recording_source(payload, [source]) is None:
            return
        reference = payload.get('id')
        candidate = musicbrainz.album_work_candidate(reference, payload, [source])
        if candidate is not None:
            found[reference] = candidate
        elif any(row.get('type-id') == musicbrainz.PERFORMANCE_RELATION
                 for row in payload.get('relations') or ()):
            contrary = True

    def consider_unambiguous(payload, source, found):
        nonlocal contrary
        if musicbrainz.unambiguous_work_source(payload, [source]) is None:
            return
        reference = payload.get('id')
        candidate = musicbrainz.unambiguous_work_candidate(reference, payload, [source])
        if candidate is not None:
            found[reference] = candidate
        elif any(row.get('type-id') == musicbrainz.PERFORMANCE_RELATION
                 for row in payload.get('relations') or ()):
            contrary = True

    try:
        for source in sources:
            found = {}
            for payload in retained.values():
                consider(payload, source, found)
            if not found:
                leads = {item['reference'] for item in subject['references'] if source in item['sources']}
                leads.update(reference for reference, payload in retained.items()
                             if musicbrainz.matches_recording(payload, source['orig_title'], source['orig_artist']))
                if len(leads) <= 4:
                    for reference in sorted(leads):
                        consider(fetch(reference), source, found)
            if not found:
                search_completed = False
                try:
                    raw_results = musicbrainz.recording_candidates(
                        source['orig_title'], source['orig_artist'],
                        album=source['album'], duration_s=source['duration_s'],
                        broaden=True, store=store)
                    search_completed = True
                except (HTTPError, IntegrationUnavailable) as error:
                    pending = pending or error
                    raw_results = []
                results = {row['id']: row for row in raw_results
                           if isinstance(row, dict) and row.get('id')
                           and musicbrainz.album_recording_source(row, [source]) is not None}
                if len(results) > 4:
                    return None, None, pending
                for reference in sorted(results):
                    consider(fetch(reference), source, found)
                if not found and not contrary and search_completed:
                    broad_rows = {row['id']: row for row in raw_results
                                  if isinstance(row, dict) and row.get('id')
                                  and musicbrainz.unambiguous_work_source(row, [source]) is not None}
                    if broad_rows:
                        for payload in retained.values():
                            consider_unambiguous(payload, source, found)
                        base_key = musicbrainz.composition_title_key(source['orig_title'])

                        def rank_broad(reference):
                            row = broad_rows[reference]
                            length = row.get('length')
                            delta = (abs(length / 1000 - source['duration_s'])
                                     if type(length) is int and length > 0 else float('inf'))
                            try:
                                score = int(row.get('score') or 0)
                            except (TypeError, ValueError):
                                score = 0
                            return (
                                not musicbrainz.matches_recording(row, source['orig_title'], source['orig_artist']),
                                not musicbrainz.release_matches(row, source['album']),
                                musicbrainz.recording_title(row.get('title')) != base_key,
                                delta,
                                -score,
                                reference,
                            )

                        ranked_refs = sorted(broad_rows, key=rank_broad)[:6]
                        for item in subject['references']:
                            if (source in item['sources']
                                    and item['reference'] not in ranked_refs
                                    and len(ranked_refs) < 6):
                                ranked_refs.append(item['reference'])
                        for reference in ranked_refs:
                            consider_unambiguous(fetch(reference), source, found)
            complete &= bool(found)
            candidates.extend(found.values())
            references.update(found)
        works = {candidate['work_reference'] for candidate in candidates}
        if contrary or len(works) > 1:
            return None, None, pending
        if not complete or not candidates:
            return None, works, pending
        return ({**candidates[0], 'candidate_recording_references': sorted(references),
                 'lookup': 'source-metadata', 'source_metadata': sources}, works, pending)
    finally:
        observations = [observation for reference, payload in fetched.items()
                        if payload.get('id') == reference
                        and (observation := musicbrainz.work_observation(payload)) is not None]
        if observations:
            entry = store.tracks.catalog_song_performers(sources[0]['video_id'])
            if entry is None or entry['recording_id'] != subject['recording_id']:
                raise SubjectChanged('Composition source changed during lookup')
            store.enrichment_state.record_metadata_observations(entry['id'], 'musicbrainz', observations,
                run_id=uuid4().hex, now=now, expected_recording_id=subject['recording_id'])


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
    if support:
        attributed = bool(performers['identities'] and {
            normalize(member['credit']) for member in performers['members']} == {
            normalize(name) for name in support['performers']})
        proof = {**support, 'supplied_writers': support['writers'], 'writers': _writer_names(support['writers']),
                 'performing_artists': list(performers['identities']) if attributed else None,
                 'source_metadata': {field: source[field] for field in SONG_SOURCE_FIELDS}}
    entry, video = performers['source_id'], source['video_id']
    fact = store.enrichment_state.source_observation_fact(entry, 'youtube', 'item', video, 'song_credits')
    previous = fact['value'] if fact is not None else None
    fresh = fact is not None and isinstance(fact.get('at'), (int, float)) and fact['at'] + WORK_REVISIT_SECONDS > now
    if fresh and previous == proof:
        return
    store.enrichment_state.record_metadata_observations(entry, 'youtube', [MetadataObservation(
        'song_credits', proof, 'item', video, 'reported', source_path='get_song_credits')],
        run_id=uuid4().hex, now=now, expected_recording_id=performers['recording_id'])
    prev_attributed = previous if isinstance(previous, dict) and previous.get('performing_artists') else None
    next_attributed = proof if isinstance(proof, dict) and proof.get('performing_artists') else None
    if prev_attributed != next_attributed:
        store.tracks.revisit_catalog_song(performers['recording_id'], source['orig_title'])


def _fetch_source_credits(store, source, youtube, *, now):
    """Fetch exact-video details and songwriter credits, retaining attributable proof."""
    video = source['video_id']
    performers = store.tracks.catalog_song_performers(video)
    if performers is None:
        raise SubjectChanged('Song credit source was removed during lookup')
    response = _youtube_lookup(youtube.get_song, video)
    if response is None:
        _retain_song_credit(store, source, performers, None, now)
        return performers, None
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
        return performers, None
    credits = _youtube_lookup(youtube.get_song_credits, video)
    if credits is None:
        _retain_song_credit(store, source, performers, None, now)
        return performers, None
    writers, performed_by = _credit_names(credits, 'written_by'), _credit_names(credits, 'performed_by')
    support = dict(video_id=video, title=details['title'], duration_s=duration,
                   channel_id=details['channelId'], writers=writers, performers=performed_by,
                   suppliers=_credit_names(credits, 'music_metadata_provided_by')) if writers else None
    _retain_song_credit(store, source, performers, support, now)
    return performers, support


def _retained_source_credits(store, source, performers, now):
    """Reuse fresh retained YouTube credits for this exact source without repeating API calls."""
    fact = store.enrichment_state.source_observation_fact(
        performers['source_id'], 'youtube', 'item', source['video_id'], 'song_credits')
    if fact is None:
        return False, None
    fresh = (
        (isinstance(fact.get('at'), (int, float)) and fact['at'] + WORK_REVISIT_SECONDS > now)
        or store.tracks.catalog_credit_sweep_current(performers['recording_id'], now)
    )
    if not fresh:
        return False, None
    proof = fact.get('value')
    if proof is None:
        return True, None
    if not isinstance(proof, dict):
        return False, None
    if proof.get('source_metadata') != {field: source[field] for field in SONG_SOURCE_FIELDS}:
        return False, None
    writers = proof.get('supplied_writers')
    performed_by = proof.get('performers')
    if not writers or not isinstance(performed_by, list):
        return False, None
    return True, dict(video_id=proof['video_id'], title=proof['title'], duration_s=proof['duration_s'],
                      channel_id=proof['channel_id'], writers=list(writers), performers=list(performed_by),
                      suppliers=list(proof.get('suppliers') or ()))


def _writer_work(store, sources, *, clients, now):
    """Use explicit writer credits from the exact official video.

    Reuse fresh retained credits captured by the independent YouTube sweep when
    available; otherwise fetch from YouTube if connected. A performer name cannot
    stand in for a songwriter. A MusicBrainz work must account for every supplied
    writer. Named parts and medleys keep their qualifiers; neither this evidence
    nor a work ID identifies the recording.
    """
    candidates, supports = [], []
    youtube = None
    youtube_resolved = False
    for source in sources:
        video = source['video_id']
        performers = store.tracks.catalog_song_performers(video)
        if performers is None:
            raise SubjectChanged('Song credit source was removed during lookup')
        reused, support = _retained_source_credits(store, source, performers, now)
        if not reused:
            if clients is None:
                return None
            if not youtube_resolved:
                youtube = account_access(catalog_client(clients()))
                youtube_resolved = True
            if youtube is None:
                raise _DisconnectedYouTube()
            performers, support = _fetch_source_credits(store, source, youtube, now=now)
        if support is None:
            return None
        writers, performed_by = support['writers'], support['performers']
        if not writers or normalize(source['orig_artist']) not in {normalize(name) for name in performed_by}:
            return None
        title = song_title(source['orig_title'])[0]
        # A retained work from another edit is a discovery lead. Exact-video
        # writers must still establish this source's composition independently.
        retained = store.tracks.catalog_work_recordings(performers['recording_id'])
        leads = {candidate['work_reference']: {'id': candidate['work_reference'], 'title': candidate['title']}
                 for payload in retained
                 if (candidate := musicbrainz.work_candidate(payload['id'], payload)) is not None
                 and musicbrainz.matches_work_title(candidate, title)}
        results = list(leads.values()) if leads else musicbrainz.work_candidates(title, writers, store=store)
        # Search matches are only leads. Verify the title and writing relations
        # again on each detailed work; ambiguity never chooses the first hit.
        results = {row['id']: row for row in results if musicbrainz.matches_work_title(row, title)}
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
            candidate = musicbrainz.writer_work_candidate(reference, payload, title, writers)
            if candidate is None and musicbrainz.matches_work_title(payload, title):
                names = {}
                for relation in payload.get('relations') or ():
                    artist = relation.get('artist') or {}
                    identity = artist.get('id')
                    if (relation.get('type') not in ('writer', 'composer', 'lyricist')
                            or relation.get('direction') != 'backward' or not identity or identity in names):
                        continue
                    try:
                        details = musicbrainz.artist_details(identity, store=store)
                    except HTTPError as error:
                        if error.code != 404:
                            raise
                        continue
                    if details.get('id') == identity:
                        names[identity] = [alias['name'] for alias in details.get('aliases') or ()
                                           if isinstance(alias, dict) and isinstance(alias.get('name'), str)]
                candidate = musicbrainz.writer_work_candidate(reference, payload, title, writers, artist_names=names)
            if candidate is not None:
                works[reference] = candidate
        if len(works) != 1:
            return None
        candidates.append(next(iter(works.values())))
        supports.append(support)
    if not candidates or len({candidate['work_reference'] for candidate in candidates}) != 1:
        return None
    return {**candidates[0], 'lookup': 'source-writer-credits', 'source_metadata': sources,
            'support': supports}
