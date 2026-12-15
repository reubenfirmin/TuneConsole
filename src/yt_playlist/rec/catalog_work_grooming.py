"""Fetch attributable song-work evidence outside catalog transactions."""

import logging
import re
from time import monotonic
from urllib.error import HTTPError
from uuid import uuid4
from weakref import WeakKeyDictionary

from yt_playlist.controllers.youtube.accounts import account_access, catalog_client
from yt_playlist.core import recording_matching
from yt_playlist.core.activity import check_stopping
from yt_playlist.core.worker_coordinator import checkpoint
from yt_playlist.providers import musicbrainz
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.util.matching import normalize
from yt_playlist.util.song_versions import song_title
from yt_playlist.repos.catalog_grooming import SONG_SOURCE_FIELDS, WORK_REVISIT_SECONDS, _mix_context
from yt_playlist.repos.metadata_observations import MetadataObservation, SubjectChanged


logger = logging.getLogger(__name__)
CREDIT_TURN_SECONDS = 5
DUPLICATE_DEDUPE_REVISIT_SECONDS = 3600
DUPLICATE_DEDUPE_TURN_SECONDS = 3
DUPLICATE_DEDUPE_MAX_MERGES = 25
MBID_DEDUPE_REVISIT_SECONDS = 3600
_MBID_DEDUPE_IDLE = WeakKeyDictionary()


def _store_epoch(store):
    read_view = getattr(store, 'read_view', None)
    if callable(read_view):
        with read_view() as reader:
            db_epoch = getattr(reader, 'db_epoch', None)
            return db_epoch() if callable(db_epoch) else None
    db_epoch = getattr(store, 'db_epoch', None)
    return db_epoch() if callable(db_epoch) else None


def _get_mbid_idle(store):
    try:
        return _MBID_DEDUPE_IDLE.get(store)
    except TypeError:
        return None


def _set_mbid_idle(store, value):
    try:
        if value is None:
            _MBID_DEDUPE_IDLE.pop(store, None)
        else:
            _MBID_DEDUPE_IDLE[store] = value
    except TypeError:
        pass


class _IncompleteYouTubeLookup(Exception):
    """A response could not be read, so it cannot replace earlier evidence."""


class _DisconnectedYouTube(Exception):
    """No catalog YouTube client is currently connected."""


def run_one(store, now, *, clients=None):
    from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming, spotify_source_resolution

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
        try:
            worked = spotify_source_resolution.run_one(store, now, connected) or worked
        except (IntegrationUnavailable, HTTPError) as error:
            unavailable = unavailable or error
    worked = _run_mbid_dedupe_one(store, now) or worked
    worked = _run_duplicate_recording_dedupe_one(store, now) or worked
    if unavailable is not None and not worked:
        raise unavailable
    return worked


def _target_rank(rec):
    sources = rec['sources']
    has_local = any(s['source_type'] == 'local' for s in sources)
    has_playable_atv = any(
        s['source_type'] == 'youtube' and s['video_type'] == 'MUSIC_VIDEO_TYPE_ATV' and s['available'] != 0
        for s in sources
    )
    has_playable_yt = any(
        s['source_type'] == 'youtube' and bool(s['video_id']) and s['available'] != 0
        for s in sources
    )
    return (
        not has_local,
        not has_playable_atv,
        not has_playable_yt,
        not bool(rec['mbids']),
        rec['first_enriched_at'] is None,
        -rec['plays'],
        rec['recording_id'],
    )


def _source_descriptor(rec, src):
    return {
        'title': rec['title'],
        'artist': rec['artist'],
        'orig_title': src['orig_title'],
        'orig_artist': src['orig_artist'],
        'album': src['album'],
        'duration_s': src['duration_s'],
        'credits': src['credits'],
        'performer_ids': src['performer_ids'],
        'performer_profiles': src.get('performer_profiles', ()),
    }


_BENIGN_ORIG_TAG_RE = re.compile(
    r'\s*[\[(]\s*(?:(?:official\s+)?(?:audio|video|music video|lyric(?:s|\s+video)?)|hd|hq|4k|8k|remaster(?:ed)?(?:\s+\d{4})?|original\s+(?:album\s+)?(?:mix|version)|album\s+version)\s*[\])]',
    re.I,
)
_EXPLICIT_VERSION_QUALIFIER_RE = re.compile(
    r'\b(?:mixed|unmixed|mix\s+cut|remix|mix|edit|live|acoustic|instrumental|demo|alternate|dub|vip|karaoke|cover|version|extended|club|rework|bootleg|sped\s+up|slowed)\b',
    re.I,
)


def _has_explicit_version_qualifier(orig_title):
    cleaned = _BENIGN_ORIG_TAG_RE.sub('', str(orig_title or ''))
    cleaned = re.sub(r'\b(?:\d{4}\s*[-–]?\s*)?remaster(?:ed)?(?:\s+\d{4})?\b', '', cleaned, flags=re.I)
    cleaned = re.sub(r'\boriginal\s+(?:\d{4}\s+)?(?:album\s+)?(?:mix|version)\b|\balbum version\b', '', cleaned, flags=re.I)
    cleaned = re.sub(r'\s*(?:[-–—]\s*|[\[(]\s*)original\s*[\])]?$', '', cleaned, flags=re.I)
    for match in re.finditer(r'[\[(]([^()\[\]]+)[\])]', cleaned):
        if _EXPLICIT_VERSION_QUALIFIER_RE.search(match.group(1)):
            return True
    parts = re.split(r'\s+[-–—]\s+', cleaned)
    if len(parts) > 1 and _EXPLICIT_VERSION_QUALIFIER_RE.search(parts[-1]):
        return True
    return False


def _orig_titles_compatible(t_desc, c_desc, t_orig, c_orig, matched_title_keys):
    o_left = recording_matching.title_keys({**t_desc, 'title': t_orig})
    o_right = recording_matching.title_keys({**c_desc, 'title': c_orig})
    if o_left & o_right:
        return True
    if _has_explicit_version_qualifier(t_orig) or _has_explicit_version_qualifier(c_orig):
        return False
    base_keys = {key for key, _ in matched_title_keys if key}
    if not base_keys:
        return False
    left_norm = f' {recording_matching.text_key(t_orig)} '
    right_norm = f' {recording_matching.text_key(c_orig)} '
    return any(f' {base} ' in left_norm and f' {base} ' in right_norm for base in base_keys)


def _sources_strictly_agree(target_rec, target_src, cand_rec, cand_src, *, aliases):
    if target_rec['mbids'] and cand_rec['mbids'] and target_rec['mbids'] != cand_rec['mbids']:
        return False
    if (
        target_src['video_type'] == 'MUSIC_VIDEO_TYPE_ATV'
        and cand_src['video_type'] == 'MUSIC_VIDEO_TYPE_ATV'
        and target_src['artist_browse_id']
        and cand_src['artist_browse_id']
        and target_src['artist_browse_id'] != cand_src['artist_browse_id']
    ):
        return False
    t_desc = _source_descriptor(target_rec, target_src)
    c_desc = _source_descriptor(cand_rec, cand_src)
    d1, d2 = recording_matching.duration(t_desc), recording_matching.duration(c_desc)
    if d1 is None or d2 is None or not recording_matching.recording_duration_matches(d1, d2):
        return False
    matched_titles = recording_matching.title_keys(t_desc) & recording_matching.title_keys(c_desc)
    if not matched_titles:
        return False
    if target_src['orig_title'] and cand_src['orig_title']:
        if not _orig_titles_compatible(t_desc, c_desc, target_src['orig_title'], cand_src['orig_title'], matched_titles):
            return False
    if recording_matching.performer_comparison(t_desc, c_desc, aliases=aliases, supported=True) != 'matched':
        return False
    m1 = target_src['mix_context'] or _mix_context({
        'orig_title': target_src['orig_title'],
        'album': target_src['album'],
    })
    m2 = cand_src['mix_context'] or _mix_context({
        'orig_title': cand_src['orig_title'],
        'album': cand_src['album'],
    })
    if (m1 is not None and m2 is not None and m1 != m2) or (m1 == 'mixed') != (m2 == 'mixed'):
        return False
    return True


def _unresolved_sources_compatible(target, cand):
    target_durations = [
        d for s in target['sources'] if (d := recording_matching.duration(s)) is not None
    ]
    for u_src in cand['sources']:
        if u_src['source_type'] != 'unresolved':
            continue
        u_dur = recording_matching.duration(u_src)
        if u_dur is not None and target_durations:
            if not any(recording_matching.recording_duration_matches(d, u_dur) for d in target_durations):
                return False
        if u_src.get('orig_title') and _has_explicit_version_qualifier(u_src['orig_title']):
            u_keys = recording_matching.title_keys({**_source_descriptor(cand, u_src), 'title': u_src['orig_title']})
            if not any(
                recording_matching.title_keys({**_source_descriptor(target, t_src), 'title': t_src['orig_title'] or target['title']}) & u_keys
                for t_src in target['sources']
            ):
                return False
    return True


def _consolidate_bucket_pair(store, snapshot, aliases, now):
    recordings = snapshot['recordings']
    excluded = snapshot['excluded_recordings']
    unlinked_videos = snapshot.get('unlinked_videos', set())
    unlinked_recordings = snapshot.get('unlinked_recordings', set())
    for bucket in snapshot['buckets']:
        eligible = [
            recordings[rid]
            for rid in bucket['recording_ids']
            if rid in recordings and rid not in excluded and recordings[rid]['sources']
        ]
        if len(eligible) < 2:
            continue
        eligible.sort(key=_target_rank)
        for idx, target in enumerate(eligible):
            for cand in eligible[idx + 1:]:
                cand_sources = cand['sources']
                yt_sources = [s for s in cand_sources if s['source_type'] == 'youtube' and s['video_id']]
                other_sources = [s for s in cand_sources if not (s['source_type'] == 'youtube' and s['video_id'])]
                if not yt_sources or any(s['source_type'] != 'unresolved' or s.get('in_playlist') for s in other_sources):
                    continue
                if (
                    (target['recording_id'], cand['recording_id']) in unlinked_recordings
                    or (cand['recording_id'], target['recording_id']) in unlinked_recordings
                    or any((target['recording_id'], c_src['video_id']) in unlinked_videos for c_src in yt_sources)
                ):
                    continue
                if not all(
                    any(_sources_strictly_agree(target, t_src, cand, c_src, aliases=aliases)
                        for t_src in target['sources'])
                    for c_src in yt_sources
                ):
                    continue
                if other_sources and not _unresolved_sources_compatible(target, cand):
                    continue
                evidence = {
                    'matched_recording_id': target['recording_id'],
                    'title': target['title'],
                    'artist': target['artist'],
                }
                for c_src in yt_sources:
                    store.tracks.associate_youtube_item(
                        c_src['video_id'],
                        target['recording_id'],
                        source='catalog_duplicate_dedupe',
                        evidence=evidence,
                        now=now,
                        same_recording=True,
                    )
                if other_sources:
                    store.tracks.merge_unresolved_recording(
                        cand['recording_id'],
                        target['recording_id'],
                        source='catalog_duplicate_dedupe',
                        evidence={**evidence, 'previous_recording_id': cand['recording_id']},
                        now=now,
                    )
                return True
    return False


def _run_duplicate_recording_dedupe_one(store, now):
    state = store.tracks.repository.duplicate_dedupe_state()
    if now < (state.get('next_at') or 0):
        return False
    cursor = state.get('cursor') or 0
    aliases = store.tracks.artist_aliases()
    deadline = monotonic() + DUPLICATE_DEDUPE_TURN_SECONDS
    worked = False
    merges = 0
    while monotonic() < deadline and merges < DUPLICATE_DEDUPE_MAX_MERGES:
        check_stopping()
        checkpoint()
        snapshot = store.tracks.repository.duplicate_recording_candidates(after_id=cursor)
        buckets = snapshot['buckets']
        if not buckets:
            store.tracks.save_duplicate_dedupe_state({'cursor': 0, 'next_at': now + DUPLICATE_DEDUPE_REVISIT_SECONDS})
            return worked
        if _consolidate_bucket_pair(store, snapshot, aliases, now):
            worked = True
            merges += 1
            continue
        if snapshot['has_more']:
            cursor = buckets[-1]['max_id']
            store.tracks.save_duplicate_dedupe_state({'cursor': cursor, 'next_at': 0})
            continue
        store.tracks.save_duplicate_dedupe_state({'cursor': 0, 'next_at': now + DUPLICATE_DEDUPE_REVISIT_SECONDS})
        return worked
    store.tracks.save_duplicate_dedupe_state({'cursor': cursor, 'next_at': 0})
    return worked


def _run_mbid_dedupe_one(store, now):
    cached = _get_mbid_idle(store)
    epoch = _store_epoch(store)
    if cached is not None and now < cached['next_at'] and epoch is not None and cached['epoch'] == epoch:
        return False
    rows = store.tracks.repository.duplicate_mbid_candidates()
    rows_sig = tuple(
        (r['recording_id'], r['id'], r['mb_recording_id'], r['title'], r['artist'],
         r['source_type'], r['video_id'], r['available'])
        for r in rows
    )
    if not rows:
        _set_mbid_idle(store, {'epoch': epoch, 'sig': (), 'next_at': now + MBID_DEDUPE_REVISIT_SECONDS})
        return False
    if cached is not None and now < cached['next_at'] and cached['sig'] == rows_sig:
        cached['epoch'] = epoch
        return False
    aliases = store.tracks.artist_aliases()
    by_mbid = {}
    for row in rows:
        by_mbid.setdefault(row['mb_recording_id'], []).append(row)
    for mbid, group in by_mbid.items():
        if len({row['recording_id'] for row in group}) < 2:
            continue
        def rank(row):
            playable = row['source_type'] == 'youtube' and bool(row['video_id']) and row['available'] != 0
            return (not playable, row['source_type'] == 'unresolved', row['recording_id'], row['id'])
        target = min(group, key=rank)
        for row in group:
            if row['recording_id'] == target['recording_id']:
                continue
            if row['source_type'] != 'youtube' or not row['video_id']:
                continue
            if not recording_matching.agrees(target, row, aliases=aliases):
                continue
            store.tracks.associate_youtube_item(
                row['video_id'], target['recording_id'],
                source='mb_recording_dedupe',
                evidence={'mb_recording_id': mbid},
                now=now, same_recording=True,
            )
            _set_mbid_idle(store, None)
            return True
    _set_mbid_idle(store, {'epoch': epoch, 'sig': rows_sig, 'next_at': now + MBID_DEDUPE_REVISIT_SECONDS})
    return False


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
