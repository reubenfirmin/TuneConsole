"""Apply FAO observations through the coordinator's existing domain write paths.

Capture is the foreground operation; projection is background work. Never call
this from a request, invent a second write connection, or groom recommendations
after applying an event. Scheduled grooming reads the accumulated evidence.
Keep the captured recording identity when sources change before projection.
"""
import json
from yt_playlist.core.worker_coordinator import finalizer


def apply(store, row):
    if row['kind'] == 'album_catalog':
        return _album_catalog(store, row['body']['data'])
    kind, now = row['kind'], row['observed_at']
    data = row['body']['data']
    if kind == 'album_notes':
        return store.album_notes.request(data['albums'], now, visible=data['visible'])
    if kind == 'choice_offer':
        from yt_playlist.core.evidence_ledger import EvidenceBudgetExceeded
        from yt_playlist.rec.choice_evidence import _issue, maintain_storage
        record = data['record']
        try:
            result = _issue(store, record, data['context'], reuse=data['reuse'])
        except EvidenceBudgetExceeded as exc:
            # Retain the journal entry and its referenced context throughout
            # recovery. Retry this local publication once; provider mutations
            # are never part of journal projection or replay.
            maintain_storage(store, now, required_bytes=exc.required_bytes)
            result = _issue(store, record, data['context'], reuse=data['reuse'])
        if data.get('window') is not None:
            _record_window(store, record, data['window'], now)
        return result
    if kind == 'choice_response':
        from yt_playlist.composition.choice_composition import responses
        from yt_playlist.core.work_errors import WorkBudgetExceeded
        result = responses(store).respond(now=now, synchronous=True, **data)
        if result is None:
            raise WorkBudgetExceeded('Listening response awaits its opportunity')
        return result
    return _apply(store, row)


@finalizer
def _record_window(store, record, window, now):
    store.rec_proposals.put_proposals('choice_window:' + record['format'],
        {'opportunity_id': record['id'], 'window': window}, now)


@finalizer
def _apply(store, row):
    kind, now = row['kind'], row['observed_at']
    data = row['body']['data']
    if kind == 'editorial':
        return store.listening_analytics.record_impressions(data['signatures'], now)
    if kind == 'story':
        return store.rec_ledger.record_story_views(data['subjects'], now)
    if kind == 'discovery':
        return store.discovery.record_discovery_impressions(now=now, **data)
    if kind == 'served':
        from yt_playlist.rec.measurement import RETAIN_DAYS
        for offer in data['offers']:
            store.rec_ledger.record_served_impressions(offer['request_id'], data['surface'],
                offer['rows'], now, prune_before=now - RETAIN_DAYS * 86400)
        return True
    if kind == 'action':
        from yt_playlist.rec.measurement import project_action
        return project_action(store, now=now, **data)
    if kind == 'listen_start':
        args = list(data['args'])
        args[-2] = json.dumps({**json.loads(args[-2]), 'capture_id': row['capture_id']})
        return store.player_events.record_player_event(*args, capture_id=row['capture_id'])
    if kind == 'duration':
        return store.tracks.learn_youtube_duration(data['video_id'], data['duration'], now=now)
    if kind == 'local_listen':
        captured = dict(data)
        recording = captured.pop('recording_id')
        # A queued observation belongs to the recording seen at capture. Never
        # reinterpret it after a file was removed or reassociated in the UI.
        if store.tracks.recording_for_source(data['media_id']) != store.tracks.resolve_recording(recording):
            return False
        return store.history.record_local_listen(played_at=now, publish_progress=False, **captured)
    if kind == 'local_rating':
        from yt_playlist.library import rating_projection
        repository = store.tracks.repository
        with repository.rating_transaction():
            if repository.recording_for_source(data['media_id']) != repository.resolve_recording(data['recording_id']):
                return False
            previous = repository.device_rating(data['media_id'])
            key = repository.rate_local_recording(data['media_id'], data['reference'], data['status'], now)
            if key is None:
                return False  # The source was removed after capture.
            rating_projection.reconcile_recordings(store, {key})
        if data['emit'] and previous != data['status'] and data['status'] in {'LIKE', 'DISLIKE'}:
            store.command_hooks.emit(data['status'].lower(), local_id=data['media_id'], at=now)
        return True
    raise ValueError(f'Unknown observation kind: {kind}')


def _album_catalog(store, data):
    from yt_playlist.library.album_catalog import remember_album
    from yt_playlist.util.music_catalog import is_owned_youtube_album, release_year, source_fields
    from yt_playlist.util.thumbnails import best_thumb

    browse, album = data['browse'], data['album']
    remember_album(store, browse, album)
    if is_owned_youtube_album(browse) or browse in store.collection.saved_album_ids():
        artist = ', '.join(row.get('name', '') for row in album.get('artists') or [] if row.get('name'))
        title = album.get('title') or ''
        for track in album.get('tracks') or []:
            if track.get('videoId') and track.get('title'):
                credit = ', '.join(row.get('name', '') for row in track.get('artists') or [] if row.get('name'))
                store.tracks.upsert_track(
                    track['videoId'], track['title'], credit or artist,
                    **source_fields({
                        **track,
                        'album': {'name': title, 'id': browse},
                        **({'year': album['year'], 'year_source': 'get_album.year'}
                           if release_year(album.get('year')) else {}),
                        'artists': track.get('artists') or album.get('artists'),
                    }),
                    thumbnail=best_thumb(track.get('thumbnails')) or best_thumb(album.get('thumbnails')),
                )
    return True
