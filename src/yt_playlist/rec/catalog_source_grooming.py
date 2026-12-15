"""Repair exact YouTube source metadata; album membership never implies official audio."""
import json
import logging
from time import monotonic
from urllib.error import HTTPError

from yt_playlist.controllers.youtube.accounts import account_access, catalog_client
from yt_playlist.core.activity import check_stopping
from yt_playlist.core.worker_coordinator import checkpoint
from yt_playlist.integrations.youtube_music_errors import YouTubeMusicError, YouTubeMusicResponseError
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.util.music_catalog import is_owned_youtube_album
from yt_playlist.util.music_catalog import release_year, source_fields
from yt_playlist.core.metadata_values import has_corrected_field
from yt_playlist.repos.catalog_source_grooming import FIELDS, LOOKUP_FIELDS, correction_fields


logger = logging.getLogger(__name__)
# Other background jobs wait for this turn, so stop starting sources after this.
TURN_SECONDS = 5


def run_one(store, now, clients):
    """Repair pending sources one after another until the turn's time limit."""
    youtube = account_access(catalog_client(clients))
    deadline = monotonic() + TURN_SECONDS
    worked, failures = False, []
    try:
        while _run_one(store, now, youtube, failures):
            worked = True
            # A failed lookup moves on to the next source on the next turn.
            if failures or monotonic() >= deadline:
                break
            check_stopping()
            checkpoint()
    except (HTTPError, IntegrationUnavailable) as error:
        # Preserve the pending provider position, but let later saved proof
        # progress during an outage just as it does without a connected client.
        # The shared YouTube access layer owns request pacing and cooldowns.
        if youtube is not None and _run_one(store, now, None):
            worked = True
        if not worked:
            raise
        logger.warning('Source metadata lookup deferred after completed repairs: %s', error)
    return worked


def _lookup(source_id, method, identity, failures=None, **options):
    """Return the readable part of a response, and whether the answer was complete."""
    try:
        response = method(identity, **options)
    except HTTPError as error:
        if error.code != 404:
            raise
        return {}, True
    except (KeyError, IndexError, TypeError, ValueError, YouTubeMusicResponseError) as error:
        # A completed response that the SDK cannot parse supplies no proof.
        # Record the check so permanently unsupported/unparseable sources do
        # not hammer YouTube every hour or on every restart. Transport failures
        # still retain the pending position through run_one above.
        logger.warning('Unparseable YouTube %s response for source %s (%s): %s: %s',
                       method.__name__, source_id, identity, type(error).__name__,
                       str(error).partition('\n')[0][:240])
        return {}, True
    except YouTubeMusicError as error:
        # The lookup did not complete, so it says nothing about this source.
        # Leave it unchecked for a later pass instead of holding every source behind it.
        logger.warning('YouTube %s did not complete for source %s (%s)', method.__name__, source_id, identity)
        if failures is not None:
            failures.append(error)
        return {}, False
    if response is None:
        return {}, True
    if not isinstance(response, dict) or not isinstance(response.get('tracks') or [], list):
        logger.warning('Invalid YouTube %s response for source %s (%s)',
                       method.__name__, source_id, identity)
        return {}, True
    tracks = response.get('tracks') or []
    if any(not isinstance(row, dict) for row in tracks):
        logger.warning('Invalid YouTube %s track rows for source %s (%s)',
                       method.__name__, source_id, identity)
        return {**response, 'tracks': [row for row in tracks if isinstance(row, dict)]}, True
    return response, True


def _run_one(store, now, youtube, failures=None):
    retained_only = youtube is None
    source = store.tracks.next_catalog_source_subject(now, retained_only=retained_only)
    year_only = False
    if source is None and not retained_only:
        # Missing source identity/type repairs keep priority. Collect dates in
        # their own cursor so complete older sources cannot delay those repairs.
        source = store.tracks.next_catalog_source_subject(now, year_only=True)
        year_only = True
    if source is None:
        # Saved proof can arrive after the provider has settled a source.
        return False if retained_only else _run_one(store, now, None)
    mask = source.get('corrected_fields_mask') or 0
    missing = {field for field in FIELDS if source[field] in (None, '')
               and not has_corrected_field(mask, *correction_fields(field))}
    fields, evidence = {}, {}
    year_missing = bool(year_only and source['album_browse_id']
                        and not is_owned_youtube_album(source['album_browse_id'])
                        and not source['year_captured'])

    def retain_year(value, release, path):
        nonlocal year_missing
        store.tracks.retain_youtube_year(source['id'], source['video_id'], value,
            album_browse_id=release, source_path=path, now=now)
        # Only account for our own retained fact. Refreshing the whole snapshot
        # here would accept a concurrent listener correction as lookup input,
        # allowing the older provider response to overwrite that correction.
        source['year_captured'] = bool(release and release == source['album_browse_id'])
        year_missing = False

    def accept(values, proof):
        for field in missing - fields.keys():
            value = values.get(field)
            if value not in (None, ''):
                fields[field], evidence[field] = value, proof

    def retain_partial():
        nonlocal source, fields, evidence
        if not fields:
            return True
        # Commit completed evidence without advancing the source cursor. The
        # next independent provider lookup may fail and must not erase proof
        # already obtained for this exact YouTube source.
        if not store.tracks.finish_catalog_source_subject(source, fields, evidence, now, advance=False, year_only=year_only):
            return False
        missing.difference_update(fields)
        fields, evidence = {}, {}
        source = store.tracks.catalog_source_subject(source['id'])
        return True

    for field, (value, proof) in source['retained'].items():
        accept({field: value}, {'video_id': source['video_id'], 'retained': proof})
    pending_lookup = bool((missing - fields.keys()).intersection(LOOKUP_FIELDS)) or year_missing
    if retained_only:
        # Move through saved evidence without visiting these YouTube sources on behalf
        # of the provider. Reconnection resumes its own pending position even
        # after the retained scan reaches its hourly deadline or restarts.
        if not store.tracks.finish_catalog_source_subject(
                source, fields, evidence, now, retained_only=True):
            return False
        if fields or source.get('recording_credit'):
            return True
        # The worker's return value controls its idle sleep. A no-op source
        # still has to yield promptly to the next retained candidate; after
        # the last one, next_subject records the scan's hourly deadline.
        return store.tracks.next_catalog_source_subject(now, retained_only=True) is not None
    checked = False
    if youtube is not None and pending_lookup:
        checked = True
        if not retain_partial():
            return False
        def accept_song_details():
            song_data, complete = _lookup(source['id'], youtube.get_song, source['video_id'], failures)
            details = song_data.get('videoDetails')
            if isinstance(details, dict) and details.get('videoId') == source['video_id']:
                video_type = details.get('musicVideoType')
                if not isinstance(video_type, str) or not video_type.strip():
                    video_type = None
                length = details.get('lengthSeconds')
                duration_s = (
                    int(length)
                    if isinstance(length, (str, int)) and not isinstance(length, bool)
                    and str(length).isdigit() and int(length) > 0
                    else None
                )
                values = {'video_type': video_type, 'duration_s': duration_s}
                proof = {'video_id': source['video_id'], 'endpoint': 'get_song',
                         'title': details.get('title'), 'video_type': video_type, 'duration_s': duration_s}
                accept(values, proof)
            return complete

        # Once exact watch proof has been retained, an album-only retry can
        # use the identified release directly. Repeating the watch call would
        # make an unrelated watch outage block an available release lookup.
        needed_lookup = (missing - fields.keys()) & set(LOOKUP_FIELDS)
        watch_needed = (bool(needed_lookup - {'album'})
                        or not source['album_browse_id'] or year_missing)
        has_get_song = hasattr(getattr(youtube, '_provider', youtube), 'get_song')
        song_only = (has_get_song and needed_lookup == {'video_type'}
                     and bool(source['album_browse_id']) and not year_missing)
        if song_only:
            checked = accept_song_details()
            if checked and 'video_type' in missing - fields.keys():
                if not retain_partial():
                    return False
                watch_needed = True
            else:
                watch_needed = False
        if watch_needed:
            response, complete = _lookup(source['id'], youtube.get_watch_playlist, source['video_id'], failures, limit=1)
            checked = (checked and complete) if song_only else complete
            for row in response.get('tracks') or []:
                if row.get('videoId') != source['video_id']:
                    continue
                values = source_fields(row)
                # A different release on a watch response cannot supply this
                # source's missing album name or change its existing release ID.
                existing_album = source['album_browse_id'] or fields.get('album_browse_id')
                if existing_album and values['album_browse_id'] != existing_album:
                    values.pop('album', None)
                    values.pop('album_browse_id', None)
                elif values['year'] is not None:
                    retain_year(values['year'], values['album_browse_id'], 'get_watch_playlist.tracks.year')
                proof = {'video_id': source['video_id'], 'endpoint': 'get_watch_playlist',
                         **{key: item for key, item in values.items()
                            if key != 'credits' and item is not None}}
                accept(values, proof)
            if not song_only and has_get_song and 'video_type' in missing - fields.keys():
                if not retain_partial():
                    return False
                checked = checked and accept_song_details()
        release = source['album_browse_id'] or fields.get('album_browse_id')
        if release and not is_owned_youtube_album(release) and ('album' in missing - fields.keys() or year_missing):
            if not retain_partial():
                return False
            album, complete = _lookup(source['id'], youtube.get_album, release, failures)
            checked = checked and complete
            # The exact requested YouTube source must occur on this release. Neither
            # an album title nor its other tracks can prove official status.
            if any(row.get('videoId') == source['video_id'] for row in album.get('tracks') or []):
                accept({'album': album.get('title')}, {'video_id': source['video_id'],
                    'endpoint': 'get_album', 'browse_id': release, 'title': album.get('title')})
                if year_missing or release_year(album.get('year')) is not None:
                    retain_year(release_year(album.get('year')), release, 'get_album.year')
    return store.tracks.finish_catalog_source_subject(source, fields, evidence, now, year_only=year_only,
                                                      checked=checked)
