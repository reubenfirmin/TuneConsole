"""Background acoustic and catalog identification loop for Local Music."""

import logging
import math
from pathlib import Path
import subprocess
import time
from uuid import uuid4

from yt_playlist.core.activity import WorkClosing, cancellable_work, check_stopping
from yt_playlist.core.local_source_policy import confirmed_source, source_available, verified_identification
from yt_playlist.core.worker_coordinator import checkpoint as worker_checkpoint
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.library import local_filename_formats, local_identification, local_identification_fallback
from yt_playlist.library.local_audio_files import (
    AUDIO_FORMATS,
    LOOKUP_RETRY_SECONDS,
    open_registered_audio,
)
from yt_playlist.library.local_music_review import catalog_review_input, registered_files
from yt_playlist.providers import acoustid

IDENTIFICATION_CHECKPOINT_SECONDS = 15
logger = logging.getLogger(__name__)


def resume_identification(music):
    with music.lock:
        if music.progress or music._identification_active or music.stopping() or not music.work.accepting:
            return
    pending_all = list(music._pending_identification())
    reschedule = False
    with music.lock:
        if music.progress or music._identification_active or music.stopping() or not music.work.accepting:
            return
        now = music.now()
        pending = [(identity, row) for identity, row, deadline in pending_all
                   if deadline is not None and deadline <= now]
        if pending:
            # Prioritize genuinely unidentified files ahead of post-identification
            # follow-up work (release-detail backfill, catalog review candidates,
            # or background audio verification of recording_metadata associations).
            pending.sort(key=lambda item: not music._is_unidentified(item[1]))
            unidentified_count = sum(1 for _, row in pending if music._is_unidentified(row))
            if unidentified_count:
                batch = music._identification_batch
                if batch is None or batch['epoch'] != music._identity_epoch:
                    batch = {'epoch': music._identity_epoch, 'checked': 0, 'total': unidentified_count}
                else:
                    batch = {**batch, 'total': max(batch['total'], batch['checked'] + unidentified_count)}
                music._identification_batch = batch
                music.identification_progress = {'checked': batch['checked'], 'total': batch['total']}
            else:
                music._identification_batch = None
                music.identification_progress = None
            music._identification_active = True
            try:
                music.work.start_worker(music._identify, args=(pending[:1], music._identity_epoch),
                                        name='local music identification', worker='local_identification')
            except WorkClosing:
                music._identification_active = False
                music._identification_batch = None
                music.identification_progress = None
            except RuntimeError:
                music._identification_active = False
                music._identification_batch = None
                music.identification_progress = None
                if music.work.accepting:
                    raise
        else:
            music._identification_batch = None
            music.identification_progress = None
            reschedule = True
    if reschedule:
        with music.lock:
            music._pending_for_retry = pending_all
        music._schedule_retry()


def pending_identification(music, *, is_available=source_available, get_verified=verified_identification,
                           get_confirmed=confirmed_source, is_acoustid_configured=acoustid.configured):
    with music.lock:
        snapshot = music._published[0]
        catalog_reviews = dict(music._catalog_reviews)
    folders = snapshot.get('folders', {})
    retries = snapshot.get('identity_retry', {})
    patterns = local_filename_formats.enabled(local_filename_formats.load(music.store.settings))
    acoustid_ready = is_acoustid_configured(music.store.settings)
    for identity, row in registered_files(snapshot).items():
        if not row.get('duration') or not is_available(row, folders[row['root']]):
            continue
        if get_verified(row):
            if 'release_details' not in row['identification']:
                yield identity, row, retries.get('musicbrainz', {}).get('at', 0)
                continue
            inputs = catalog_review_input(row, verified=get_verified)
            if catalog_reviews.get(identity, (None,))[0] != inputs:
                yield identity, row, retries.get('catalog', {}).get('at', 0)
            continue
        association = get_confirmed(row)
        # A names-and-duration catalog link does not identify the file's
        # audio. Let its independent AcoustID/MusicBrainz work continue.
        if association and association.get('basis') != 'recording_metadata':
            continue
        if not acoustid_ready:
            continue
        saved_evidence = row.get('identity_evidence')
        evidence = local_identification.reconsider_evidence(saved_evidence, row) if saved_evidence else None
        policy_pending = evidence != saved_evidence
        fallback = evidence.get('fallback', {}) if evidence else {}
        if evidence and (evidence['reason'] in ('no_match', 'metadata_duration')
                         or (fallback and not fallback.get('complete'))):
            if local_identification_fallback.pending(evidence, settings=music.store.settings):
                deadline = fallback.get('retry_at', 0)
                if fallback.get('waiting_for_youtube') and music.youtube() is None:
                    deadline = None
                yield identity, row, deadline
            continue
        filename_pending = bool(evidence and evidence['reason'] in ('ambiguous', 'weak_match') and (
            evidence.get('filename_matcher') != local_identification.FILENAME_MATCHER_VERSION
            or evidence.get('filename_formats') != patterns))
        if (evidence is None or policy_pending or evidence['reason'] == 'metadata_pending' or filename_pending
                or local_identification.review_metadata_pending(evidence)):
            provider = 'musicbrainz' if evidence else 'acoustid'
            deadline = retries.get(provider, {}).get('at', 0)
            if evidence and evidence['reason'] != 'metadata_pending' and not filename_pending and deadline is not None:
                deadline = max(deadline, local_identification.review_metadata_retry_at(evidence))
            yield identity, row, deadline


def apply_identification(music, results, epoch):
    with music.lock:
        if not results or music.progress or epoch != music._identity_epoch:
            return
    snapshot = music.snapshot
    files = snapshot['files'].copy()
    for identity, (previous, result) in results.items():
        row = files.get(identity)
        if (row and row['root'] in snapshot['folders'] and row['revision'] == previous['revision']
                and row.get('review_token') == previous.get('review_token')):
            files[identity] = {**row, **result, 'review_token': uuid4().hex}
    if files != snapshot['files']:
        music._publish({**snapshot, 'files': files}, previous_files=snapshot)


def identify_audio(music, root, row):
    try:
        with open_registered_audio(root, row) as audio:
            demuxer = AUDIO_FORMATS[Path(row['file']).suffix.lower()][1]
            encoded = local_identification.fingerprint(audio, demuxer)
    except (OSError, subprocess.SubprocessError):
        logger.info('Could not fingerprint local audio %s', row['file'], exc_info=True)
        encoded = None
    return (local_identification.acoustic_evidence(encoded, row, store=music.store) if encoded
            else {'reason': 'fingerprint_unavailable'})


def finish_identification(music, results, epoch, retries, *, checked_unidentified=0,
                          get_verified=verified_identification):
    pending_items = None
    try:
        music._apply_identification(results, epoch)
        with music.lock:
            still_active = epoch == music._identity_epoch and not music.progress and not music.stopping()
        if still_active:
            pending_items = list(music._pending_identification())
            pending_providers = {'musicbrainz' if get_verified(row)
                                 and 'release_details' not in row['identification'] else
                                 'catalog' if get_verified(row) else
                                 'musicbrainz' if row.get('identity_evidence') else 'acoustid'
                                 for _, row, _ in pending_items}
            if music._save_identity_retry({provider: retry for provider, retry in retries.items()
                                           if provider in pending_providers}):
                pending_items = list(music._pending_identification())
    except Exception:
        logger.exception('Could not save local music identification')
    finally:
        if pending_items is None:
            pending_items = list(music._pending_identification())
        now = music.now()
        with music.lock:
            music._identification_active = False
            more_unidentified = (
                epoch == music._identity_epoch and not music.progress and not music.stopping()
                and music.work.accepting
                and any(deadline is not None and deadline <= now and music._is_unidentified(row)
                        for _, row, deadline in pending_items)
            )
            batch = music._identification_batch
            if more_unidentified and batch is not None and batch['epoch'] == epoch:
                batch['checked'] = min(batch['total'], batch['checked'] + checked_unidentified)
                music.identification_progress = {'checked': batch['checked'], 'total': batch['total']}
            else:
                music._identification_batch = None
                music.identification_progress = None
            music._pending_for_retry = pending_items
        music._schedule_retry()


def run_identification_batch(music, pending, epoch, *, retry_seconds=LOOKUP_RETRY_SECONDS,
                             get_verified=verified_identification):
    results = {}
    started = time.monotonic()
    retries = music.snapshot.get('identity_retry', {}).copy()
    blocked = set()
    checked_unidentified = 0

    def attempt(provider, lookup):
        try:
            result = lookup()
        except IntegrationUnavailable as error:
            logger.info('Local recording lookup deferred: %s', error)
            at = music.now() + retry_seconds
            if math.isfinite(error.retry_at):
                at = max(at, error.retry_at)
            retries[provider] = {'at': at}
            blocked.add(provider)
            return None
        retries.pop(provider, None)
        return result

    try:
        with cancellable_work(music.stopping):
            for _index, (identity, row) in enumerate(pending, start=1):
                worker_checkpoint()
                check_stopping()
                if music.progress or epoch != music._identity_epoch:
                    break
                root = Path(row['root'])
                if not music._file_current(root, row):
                    music.observe_unavailable_folder(row['root'])
                    if music.snapshot['folders'].get(row['root'], {}).get('available', True):
                        results[identity] = row, {'identity_evidence': {'reason': 'file_changed'}}
                    continue
                if get_verified(row):
                    if 'release_details' not in row['identification']:
                        metadata_at = retries.get('musicbrainz', {}).get('at', 0)
                        if 'musicbrainz' in blocked or metadata_at > music.now():
                            continue
                        refreshed = attempt('musicbrainz', lambda: local_identification.complete_verified_metadata(
                            row['identification'], store=music.store))
                        if not music._file_current(root, row):
                            results[identity] = row, {'identity_evidence': {'reason': 'file_changed'}}
                        elif refreshed is not None:
                            results[identity] = row, {'identification': refreshed}
                    else:
                        music._find_catalog_candidates(identity, row, epoch)
                    if time.monotonic() - started >= IDENTIFICATION_CHECKPOINT_SECONDS:
                        music._apply_identification(results, epoch)
                        results.clear()
                        started = time.monotonic()
                    continue
                evidence = row.get('identity_evidence')
                if evidence is None and 'acoustid' not in blocked:
                    evidence = attempt('acoustid', lambda: music._identify_audio(root, row))
                if evidence is None:
                    continue
                evidence = local_identification.reconsider_evidence(evidence, row)
                result = {'identity_evidence': evidence}
                fallback = evidence.get('fallback', {})
                metadata_at = retries.get('musicbrainz', {}).get('at', music.now())
                if evidence['reason'] in ('no_match', 'metadata_duration') or (fallback and not fallback.get('complete')):
                    result = local_identification_fallback.resolve(music, row, evidence)
                elif 'musicbrainz' not in blocked and metadata_at is not None and metadata_at <= music.now():
                    if evidence['reason'] == 'metadata_pending':
                        result = attempt('musicbrainz', lambda: local_identification.resolve_evidence(
                            evidence, row, store=music.store, now=music.now())) or result
                    elif (evidence['reason'] in ('ambiguous', 'weak_match')
                          or local_identification.review_metadata_pending(evidence)):
                        result = attempt('musicbrainz', lambda: local_identification.resolve_ambiguous_evidence(
                            evidence, row, store=music.store, now=music.now())) or result
                if result['identity_evidence']['reason'] == 'metadata_duration':
                    result = local_identification_fallback.resolve(music, row, result['identity_evidence'])
                if not music._file_current(root, row):
                    result = {'identity_evidence': {'reason': 'file_changed'}}
                if result.get('identification') or result['identity_evidence'] != row.get('identity_evidence'):
                    results[identity] = row, result
                if music._is_unidentified(row):
                    checked_unidentified += 1
                    with music.lock:
                        batch = music._identification_batch
                        if batch is not None and batch['epoch'] == epoch:
                            checked = min(batch['total'], batch['checked'] + checked_unidentified)
                            music.identification_progress = {'checked': checked, 'total': batch['total']}
                if time.monotonic() - started >= IDENTIFICATION_CHECKPOINT_SECONDS:
                    music._apply_identification(results, epoch)
                    results.clear()
                    started = time.monotonic()
    except WorkClosing:
        pass
    except Exception:
        logger.exception('Local music identification could not finish')
        for provider in ('acoustid', 'musicbrainz', 'catalog'):
            retries[provider] = {'at': max(music.now() + retry_seconds,
                                           retries.get(provider, {}).get('at', 0))}
    finally:
        music._finish_identification(results, epoch, retries, checked_unidentified=checked_unidentified)
