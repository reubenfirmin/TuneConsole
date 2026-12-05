"""Repair exact YouTube source metadata; album membership never implies official audio."""
import json
import logging
from urllib.error import HTTPError

from yt_playlist.core.accounts import catalog_client
from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
from yt_playlist.integrations.youtube_music_errors import YouTubeMusicResponseError
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.util.music_catalog import release_year, source_fields
from yt_playlist.repos.catalog_source_grooming import FIELDS, LOOKUP_FIELDS, correction_fields


logger = logging.getLogger(__name__)


def run_one(store, now, clients):
    youtube = YouTubeMusicAccess.for_client(catalog_client(clients))
    try:
        return _run_one(store, now, youtube)
    except (HTTPError, IntegrationUnavailable) as error:
        # Preserve the pending provider position, but let later saved proof
        # progress during an outage just as it does without a connected client.
        # The shared YouTube access layer owns request pacing and cooldowns.
        if youtube is not None and _run_one(store, now, None):
            logger.warning('Source metadata lookup deferred while saved evidence progresses: %s', error)
            return True
        raise


def _lookup(source_id, method, identity, **options):
    try:
        response = method(identity, **options)
    except HTTPError as error:
        if error.code != 404:
            raise
        return {}
    except (KeyError, IndexError, TypeError, ValueError, YouTubeMusicResponseError) as error:
        # A completed response that the SDK cannot parse supplies no proof.
        # Finish this source so later sources and artist investigations run;
        # missing fields remain eligible on the next hourly sweep. Transport
        # failures still retain the pending position through run_one above.
        logger.warning('Unparseable YouTube %s response for source %s (%s): %s: %s',
                       method.__name__, source_id, identity, type(error).__name__,
                       str(error).partition('\n')[0][:240])
        return {}
    if response is None:
        return {}
    if not isinstance(response, dict) or not isinstance(response.get('tracks') or [], list):
        logger.warning('Invalid YouTube %s response for source %s (%s)',
                       method.__name__, source_id, identity)
        return {}
    tracks = response.get('tracks') or []
    if any(not isinstance(row, dict) for row in tracks):
        logger.warning('Invalid YouTube %s track rows for source %s (%s)',
                       method.__name__, source_id, identity)
        return {**response, 'tracks': [row for row in tracks if isinstance(row, dict)]}
    return response


def _run_one(store, now, youtube):
    retained_only = youtube is None
    source = store.tracks.next_catalog_source_subject(now, retained_only=retained_only)
    year_only = False
    if source is None and not retained_only:
        # Missing source identity/type repairs keep priority. Collect dates in
        # their own cursor so complete older sources cannot delay those repairs.
        source = store.tracks.next_catalog_source_subject(now, year_only=True)
        year_only = True
    if source is None:
        return False
    corrected = json.loads(source['metadata_corrected_fields'] or '{}')
    missing = {field for field in FIELDS if source[field] in (None, '')
               and not any(corrected.get(key) for key in correction_fields(field))}
    fields, evidence = {}, {}
    year_missing = bool(year_only and source['album_browse_id'] and not source['year_captured'])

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
    if youtube is not None and pending_lookup:
        if not retain_partial():
            return False
        # Once exact watch proof has been retained, an album-only retry can
        # use the identified release directly. Repeating the watch call would
        # make an unrelated watch outage block an available release lookup.
        watch_needed = (bool((missing & set(LOOKUP_FIELDS)) - {'album'})
                        or not source['album_browse_id'] or year_missing)
        if watch_needed:
            response = _lookup(source['id'], youtube.get_watch_playlist, source['video_id'], limit=1)
            for row in (response or {}).get('tracks') or []:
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
                         'title': row.get('title'), **source_fields(row)}
                accept(values, proof)
        release = source['album_browse_id'] or fields.get('album_browse_id')
        if release and ('album' in missing - fields.keys() or year_missing):
            if not retain_partial():
                return False
            album = _lookup(source['id'], youtube.get_album, release)
            # The exact requested YouTube source must occur on this release. Neither
            # an album title nor its other tracks can prove official status.
            if any(row.get('videoId') == source['video_id'] for row in (album or {}).get('tracks') or []):
                accept({'album': album.get('title')}, {'video_id': source['video_id'],
                    'endpoint': 'get_album', 'browse_id': release, 'title': album.get('title')})
                if year_missing or release_year(album.get('year')) is not None:
                    retain_year(release_year(album.get('year')), release, 'get_album.year')
    return store.tracks.finish_catalog_source_subject(source, fields, evidence, now, year_only=year_only)
