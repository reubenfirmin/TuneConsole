"""Track query controller: local facts with a live-fallback acquisition for unknown videos."""
from collections import OrderedDict
import threading
import time

from yt_playlist.controllers.youtube.accounts import catalog_client
from yt_playlist.core.local_source_policy import confirmed_source, verified_identification
from yt_playlist.util.duration import parse_duration
from yt_playlist.util.thumbnails import best_thumb


_SONG_PREVIEW_CACHE_MAX = 256
_SONG_PREVIEW_CACHE_TTL_S = 900.0
_SONG_PREVIEW_EMPTY_TTL_S = 60.0
_SONG_PREVIEW_CACHE = OrderedDict()
_SONG_PREVIEW_LOCK = threading.Lock()


VARIATION_KINDS = {'live_of': 'Live', 'remix_of': 'Remix', 'edit_of': 'Edit',
                   'alternate_take_of': 'Alternate take', 'cover_of': 'Cover'}


def variants(store, track, relationships):
    """Show storage sources as rows and the shared recording identity as their group."""
    current = track['recording_id']
    labels = {current: ''}
    for link in relationships['relationships']:
        if link['status'] != 'accepted' or link['kind'] not in ('version_group', *VARIATION_KINDS):
            continue
        if related := link.get('related_recording'):
            labels[related] = VARIATION_KINDS.get(link['kind'], '')
    for members in relationships['group_members'].values():
        for member in members:
            labels.setdefault(member['id'], '')
    inputs = store.tracks.recording_variant_inputs(labels)
    groups = {}
    for source in inputs['sources']:
        recording = source['recording_id']
        row = {**source, 'duration': source['duration_s'], 'year': source['mb_year'],
               'plays': None, 'liked': bool(source['liked']),
               'can_like': not source['identity_key'].startswith('@local-recording:')}
        if source['source_type'] == 'local':
            details = source['local_file']['details']
            identification = verified_identification(details)
            # The decision separates storage sources; the file's own audio
            # identification remains intact.
            association = confirmed_source({**details, 'revision': source['local_file']['revision']})
            prior = details.get('identity_review', {}).get('source_association')
            if association or prior:
                row['source_link'] = {
                    'action': 'unlink' if association else 'undo', 'kind': 'local',
                    'token': details.get('review_token', str(source['local_file']['revision'][-1])),
                    'video': (association or prior)['video_id'],
                }
            row.update(variant_source='Local',
                       mb_reference=identification['recording_id'] if identification else None,
                       source_title=source['local_path'], available=int(bool(source['source_available'])
                                                            and bool(source['local_present'])))
        elif source['video_id']:
            row.update(variant_source='YouTube', source_label=source['video_id'],
                       source_href='https://music.youtube.com/watch?v=' + source['video_id'])
        else:
            row.update(variant_source='Catalog', source_label=source.get('album') or '')
        groups.setdefault(recording, []).append(row)
    mixed_titles = {group[0]['title'].removesuffix(' (Mixed)').casefold()
                    for group in groups.values() if group[0]['title'].endswith(' (Mixed)')
                    or any(source['mix_context'] == 'mixed' for source in group)}
    rows = []
    for group_index, recording in enumerate(sorted(groups, key=lambda rid: (rid != current, rid)), 1):
        group = groups[recording]
        has_local = any(source['source_type'] == 'local' for source in group)
        title = group[0]['title']
        context = next((source['mix_context'] for source in group if source['mix_context']), None)
        variation = labels[recording] or ('Mixed' if context == 'mixed' or title.endswith(' (Mixed)')
                                        else 'Unmixed' if context == 'unmixed' or title.casefold() in mixed_titles
                                        else '')
        year = next((source['year'] for source in group if source['year']), None)
        thumbnail = next((source['thumbnail'] for source in group if source['thumbnail']), None)
        for index, row in enumerate(group):
            link = row.get('source_link')
            if link and link['kind'] == 'local' and link['action'] == 'unlink':
                youtube_source = next((source for source in group if source['video_id'] == link['video']), None)
                if youtube_source is None or youtube_source['source_review_id']:
                    # One decision owns both kinds of evidence for this pair.
                    # A revoked YouTube source link must not be recreated from a saved
                    # audio comparison, nor offer a second ineffective Unlink.
                    row.pop('source_link')
            if row['video_id'] and row['source_review_id']:
                unlinked = row['source_review_disposition'] == 'unlinked'
                if has_local or unlinked:
                    row['source_link'] = {
                        'action': 'undo' if unlinked else 'unlink', 'kind': 'youtube',
                        'token': str(row['source_review_id']),
                    }
            row.update(variation=variation, variant_first=index == 0,
                       variant_index=group_index,
                       variant_year=year, thumbnail=row['thumbnail'] or thumbnail)
            rows.append(row)
    return rows


def change_source_link(store, music, source, action, *, now):
    """Remove/reinstate an existing local/YouTube link, never identify a YouTube song."""
    link = source['source_link']
    if link['kind'] == 'local':
        return music.review_identity(source['local_id'], link['token'],
                                     'unlink_source' if action == 'unlink' else 'undo', link['video'])
    store.tracks.edit_recording_relationships(
        source['video_id'], 'unlink_musicbrainz_recording' if action == 'unlink' else 'undo_musicbrainz_recording',
        now=now, expected_recording=source['recording_id'], expected_review=int(link['token']))
    return True


def _cached_song_preview(store, client, video_id):
    if client is None:
        return {}
    get_song = getattr(client, 'get_song', None)
    fn_identity = getattr(get_song, '__func__', get_song)
    cache_key = (id(store), video_id)
    now = time.monotonic()
    with _SONG_PREVIEW_LOCK:
        entry = _SONG_PREVIEW_CACHE.get(cache_key)
        if entry is not None:
            cached_store, cached_fn, cached_details, expires_at = entry
            if cached_store is store and cached_fn == fn_identity and now < expires_at:
                _SONG_PREVIEW_CACHE.move_to_end(cache_key)
                return cached_details
            _SONG_PREVIEW_CACHE.pop(cache_key, None)
    details = (client.get_song(video_id) or {}).get('videoDetails') or {}
    ttl = _SONG_PREVIEW_CACHE_TTL_S if details.get('title') else _SONG_PREVIEW_EMPTY_TTL_S
    with _SONG_PREVIEW_LOCK:
        _SONG_PREVIEW_CACHE[cache_key] = (store, fn_identity, details, time.monotonic() + ttl)
        _SONG_PREVIEW_CACHE.move_to_end(cache_key)
        while len(_SONG_PREVIEW_CACHE) > _SONG_PREVIEW_CACHE_MAX:
            _SONG_PREVIEW_CACHE.popitem(last=False)
    return details


def detail(store, client_provider, video_id, hints, logger=None):
    """Return (track, known). `hints` are query-string defaults for an unknown track."""
    track = store.tracks.track_detail(video_id)
    known = track is not None
    if track is None:
        track = {field: (hints.get(field) or '')[:1000] for field in
                 ('title', 'artist', 'album', 'album_browse', 'artist_browse', 'thumbnail', 'duration')}
        # Most discovery links already carry their preview. A bare shared URL can
        # still resolve live without acquiring library or discovery membership.
        if not track['title']:
            try:
                client = catalog_client(client_provider())
                details = _cached_song_preview(store, client, video_id)
                track.update(title=details.get('title') or '', artist=details.get('author') or '',
                             artist_browse=details.get('channelId') or '',
                             duration=details.get('lengthSeconds'),
                             thumbnail=best_thumb((details.get('thumbnail') or {}).get('thumbnails')))
            except Exception:
                if logger is not None:
                    logger.info('Track preview unavailable for %s', video_id, exc_info=True)
        track['video_id'] = video_id
        track['playlists'] = []
    track['duration'] = parse_duration(track.get('duration'))
    for field in ('artist', 'album'):
        track[field] = track.get(field) or ''
    track['title'] = track.get('title') or 'Unknown track'
    track['thumbnail'] = track.get('thumbnail') or f'https://i.ytimg.com/vi/{video_id}/hqdefault.jpg'
    return track, known


HISTORY_LEDGER_LIMIT = 2000


def history(store, video_id, track=None):
    ledger, _ = store.tracks.track_play_ledger(track['recording_id'], limit=HISTORY_LEDGER_LIMIT) if track else ([], False)
    return {'track': track or {'video_id': video_id}, 'ledger': ledger,
            'listening_times': [row['sort_at'] for row in ledger]}


def profile_evidence(store, track, known):
    if not known:
        return None, [], False
    profile = store.musical_profiles.by_keys([track['identity_key']]).get(track['identity_key'])
    if not profile:
        return None, [], False
    sources, truncated = store.musical_profiles.provenance_sources(
        track['identity_key'], profile.get('source_versions', []))
    return profile, sources, truncated
