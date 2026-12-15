"""Resolve unresolved Spotify history recordings against YouTube Music incrementally."""
from __future__ import annotations

import logging
from time import monotonic

from yt_playlist.controllers.spotify_library_parse import source_description
from yt_playlist.controllers.youtube.accounts import account_access, catalog_client
from yt_playlist.core import recording_matching
from yt_playlist.core.activity import check_stopping
from yt_playlist.core.worker_coordinator import checkpoint
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.providers import musicbrainz, spotify

logger = logging.getLogger(__name__)
TURN_SECONDS = 5
REVISIT_SECONDS = 30 * 86400


def _retained_sources(store):
    merged = {}
    for document in store.history.repository.spotify_source_documents():
        for uri, row in (store.history._spotify_sources(document) or {}).items():
            merged[uri] = {**merged.get(uri, {}), **row}
    return merged


def _retain_enriched(store, uri, source):
    documents = store.history.repository.spotify_source_documents()
    if not documents:
        return
    payload = {**source, 'spotify_uri': uri}
    for document in documents:
        store.history.retain_spotify_sources(document['id'], [payload])


def _enrich_unresolved_metadata(store, subject, source, now):
    facts = None
    with spotify.access(store):
        facts = spotify.track_metadata(subject['source_ref'])
    if not facts:
        return source
    updated = source_description(source, facts)
    if updated.get('duration_s') and not subject.get('duration_s'):
        store.tracks.metadata_choices.select(
            subject['id'], 'duration_s', max(1, round(updated['duration_s'])), 'spotify_export', now=now)
    if updated.get('artists'):
        store.tracks.artists.observe_spotify(
            subject['id'], updated.get('artist') or subject['artist'], updated['artists'], now=now)
    _retain_enriched(store, subject['source_ref'], updated)
    return updated


def run_one(store, now, clients):
    """Resolve pending Spotify-only recordings to YouTube Music within one bounded turn."""
    youtube = account_access(catalog_client(clients))
    if youtube is None:
        return False
    deadline = monotonic() + TURN_SECONDS
    worked = False
    retained = None
    attempted = set()
    while monotonic() < deadline:
        check_stopping()
        checkpoint()
        subject = store.tracks.repository.next_unresolved_spotify_subject(now - REVISIT_SECONDS)
        if subject is None or subject['id'] in attempted:
            break
        attempted.add(subject['id'])
        if retained is None:
            retained = _retained_sources(store)
        source = {
            'title': subject['title'],
            'artist': subject['artist'],
            'album': subject.get('album') or '',
        }
        if subject.get('duration_s'):
            source['duration_s'] = subject['duration_s']
        if subject.get('credits'):
            source['artists'] = subject['credits']
        if prior := retained.get(subject['source_ref']):
            source = source_description(source, prior)
        if not source.get('duration_s') or len(source.get('artists') or ()) <= 1:
            try:
                source = _enrich_unresolved_metadata(store, subject, source, now)
            except IntegrationUnavailable:
                if not source.get('duration_s'):
                    break
            except Exception:
                logger.debug('Spotify track metadata lookup deferred for %s', subject['source_ref'], exc_info=True)
        matcher = store.tracks.recording_matcher()
        non_unresolved = [
            candidate
            for key in recording_matching.index_keys(source)
            for candidate in matcher.by_title.get(key, ())
            if candidate.get('source_type') != 'unresolved' and candidate.get('recording_id') != subject['recording_id']
        ]
        if non_unresolved:
            with musicbrainz.access(store):
                existing = matcher.select(source, non_unresolved, youtube=True, enrich=True)
            if existing.get('match'):
                target_id = existing['match']['recording_id']
                if store.tracks.merge_unresolved_recording(
                    subject['recording_id'], target_id,
                    source='spotify_catalog_resolution',
                    evidence={'spotify_uri': subject['source_ref'], 'target_recording_id': target_id},
                    now=now,
                ):
                    worked = True
                continue
        with musicbrainz.access(store):
            decision = matcher.youtube(source, youtube)
        if decision.get('match'):
            match = decision['match']
            existing = store.tracks.repository.entry_for_source(match['videoId'], None)
            if existing is not None and existing['recording_id'] != subject['recording_id']:
                if store.tracks.merge_unresolved_recording(
                    subject['recording_id'], existing['recording_id'],
                    source='spotify_youtube_resolution',
                    evidence={'spotify_uri': subject['source_ref'], 'video_id': match['videoId']},
                    now=now,
                ):
                    worked = True
            elif store.tracks.promote_unresolved_to_youtube(subject['id'], subject['recording_id'], match, now=now):
                worked = True
        elif decision.get('status') == 'lookup_failed':
            break
        else:
            store.tracks.repository.mark_unresolved_checked(subject['id'], now)
            worked = True
    return worked
