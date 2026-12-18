"""Save frontend ratings on the writer; process their durable follow-ups separately."""
import logging
from math import inf, nextafter
import time

from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.controllers.youtube.ratings import confirm_rating
from yt_playlist.core.playback_inbox import inbox
from yt_playlist.core.worker_coordinator import finalizer, require_compute_phase
from yt_playlist.library import rating_projection

logger = logging.getLogger(__name__)
STATUSES = {'LIKE', 'DISLIKE', 'INDIFFERENT'}


def save(store, recording, status, now, *, video=None, playback=None, player_target=None,
         advance=False, listening_choice=''):
    if status not in STATUSES:
        raise ActionInputError('rating_invalid')
    track = store.tracks.recording_detail(recording) if recording is not None else None
    if recording is not None and track is None:
        return {'ok': False}
    if track:
        recording = track['recording_id']
    if player_target:
        playing, account = player_target
        # Keep the recording choice local if the clicked source was reassociated.
        if (store.tracks.recording_for_source(playing) != recording if track else playing != video):
            account = None
    else:
        # An unrelated player snapshot cannot change the account of a library action.
        playing = None
        try:
            account = store.accounts.get_master_account().id
        except ValueError:
            account = None
    if recording is None and account is None:
        return {'ok': False}
    if track:
        videos = []
        if account is not None:
            videos = list(store.tracks.recording_rating_statuses(recording, account))
            if playing and playing not in videos:
                videos.insert(0, playing)
            elif not videos and not track['rating_local_id'] and track['rating_video_id']:
                videos = [track['rating_video_id']]
    else:
        videos = [video] if isinstance(video, str) and video.strip() else []
        if not videos:
            raise ActionInputError('song_required')
    data = dict(recording_id=recording, status=status, videos=videos, playback=playback,
                advance=advance, listening_choice=listening_choice)
    retained_at = store.tracks.repository.recording_rating_time(recording) if recording is not None else 0
    now = max(now, nextafter(retained_at, inf) if retained_at else 0)
    queue = inbox(store)
    row = queue.capture_record('recording_rating', account, {'data': data}, now)
    result = project(store, row)
    if result['ok']:
        queue.file.mark_frontend_applied(row)
    return result


@finalizer
def project(store, row):
    """Publish the captured action in one short local transaction."""
    with store.tracks.repository.rating_transaction():
        return _project(store, row)


def _project(store, row):
    data, account, now = row['body']['data'], row['account_id'], row['observed_at']
    recording = store.tracks.resolve_recording(data['recording_id']) if data['recording_id'] is not None else None
    if data['recording_id'] is not None and recording is None:
        return {'ok': False}
    videos = [video for video in data['videos'] if recording is None
              or store.tracks.recording_for_source(video) == recording]
    remote_changed = any((store.tracks.item_rating(account, video) or {}).get('status') != data['status']
                         for video in videos) if account is not None else False
    previous_device = store.tracks.repository.recording_device_rating(recording) if recording is not None else None
    if account is not None and any(item.id == account for item in store.accounts.get_accounts()):
        context = data.get('playback')
        rating_projection.record_observations(store, account,
            dict.fromkeys(videos, data['status']), source='action', now=now,
            capture_id=row['capture_id'],
            playlist=context.get('playlist') if context and context['account_id'] == account else None)
    if recording is not None:
        key = store.tracks.repository.rate_recording(recording, data['status'], now)
        if key:
            rating_projection.reconcile_recordings(store, {key})
        if (not remote_changed and (previous_device or {}).get('status', 'INDIFFERENT') != data['status']
                and data['status'] in {'LIKE', 'DISLIKE'}):
            store.command_hooks.emit(data['status'].lower(), recording_id=recording, at=now)
    if recording is not None:
        status = store.tracks.repository.recording_rating_status(recording)
    elif account is not None and videos:
        status = (store.tracks.item_rating(account, videos[0]) or {}).get('status', 'INDIFFERENT')
    else:
        status = data['status']
    return {'ok': True, 'recording_id': recording, 'status': status}


def attribute(store, row):
    """Credit the original click on a worker, outside local rating publication."""
    data, account, now = row['body']['data'], row['account_id'], row['observed_at']
    recording = store.tracks.resolve_recording(data['recording_id']) if data['recording_id'] is not None else None
    if data['recording_id'] is not None and recording is None:
        return
    videos = [video for video in data['videos'] if recording is None
              or store.tracks.recording_for_source(video) == recording]
    context = data.get('playback')
    # A later click that cleared or changed this skull never sent its Skip.
    if (data['status'] == 'DISLIKE' and data.get('advance') and context
            and context['account_id'] == account and recording is not None
            and store.tracks.repository.recording_rating_status(recording) == 'DISLIKE'):
        _record_rating_advance(store, row, recording, context)
    if context and context['account_id'] == account and context.get('video_id') in videos:
        from yt_playlist.composition.choice_composition import playback
        playback(store, synchronous=True).save_rating(account, context['playlist'], context['video_id'],
            row['capture_id'], context['at'], now, status=data['status'])
    if data['status'] == 'LIKE':
        if data.get('listening_choice') and recording is not None:
            from yt_playlist.rec.search_choices import liked
            liked(store, data['listening_choice'], recording, now)


@finalizer
def _record_rating_advance(store, row, recording, context):
    """Retain the clicked intent, never a native completion acknowledgement.

    YouTube's thumb can advance without an explicit Next click. The ordinary
    exit still belongs in listening history, but must not teach a second skip.
    Bind this exemption to the original account/song/clock and deduplicate it
    through the rating capture so delivery retries cannot invent more intent.
    """
    video = context.get('video_id')
    if not video or store.tracks.recording_for_source(video) != recording:
        return
    store.player_events.record_player_event(context['account_id'], 'next', video,
        context.get('position'), context.get('duration'), context.get('playlist'),
        '{"rating_advance":true}', context['at'], capture_id='rating-advance:' + row['capture_id'])


_RATING_FILE_PREFIX = 'recording_rating-'


def _deferred_blocked(entry, capture_id, latest, clients, now_mono):
    account = entry['account_id']
    if not any(latest.get((account, video)) == capture_id for video in entry['videos']):
        return False
    if entry['waiting_client']:
        return clients.get(account) is None
    return entry['retry_at'] > now_mono


def deliver(store, clients, *, mirror=None, limit=8, provider_cooldown=0.0, has_more=None):
    """Provider calls own no writer. An unavailable early item cannot block later ones."""
    from yt_playlist.core import fao
    from yt_playlist.core.work_errors import WorkBudgetExceeded

    require_compute_phase()
    queue, completed = inbox(store), 0
    deferred = getattr(queue, '_deferred_ratings', None)
    if deferred is None:
        deferred = queue._deferred_ratings = {}
    if provider_cooldown <= 0:
        deferred.clear()

    entries_on_disk = [
        (name, name[21 + len(_RATING_FILE_PREFIX):-5])
        for name in queue.file.names()
        if name[21:].startswith(_RATING_FILE_PREFIX)
    ]
    present_ids = {cid for _, cid in entries_on_disk}
    for stale in set(deferred) - present_ids:
        deferred.pop(stale, None)

    unread_names = [name for name, cid in entries_on_disk if cid not in deferred]
    loaded = ({row['capture_id']: row for row in queue.file.rows(kind='recording_rating', names=unread_names)}
              if unread_names else {})

    latest = {}
    for _, cid in entries_on_disk:
        if (info := deferred.get(cid)) is not None:
            account, videos = info['account_id'], info['videos']
        elif (row := loaded.get(cid)) is not None:
            account, videos = row['account_id'], row['body']['data']['videos']
        else:
            continue
        for video in videos:
            latest[account, video] = cid

    if deferred:
        now_mono = time.monotonic()
        woken_names = []
        for name, cid in entries_on_disk:
            info = deferred.get(cid)
            if info is not None and not _deferred_blocked(info, cid, latest, clients, now_mono):
                deferred.pop(cid, None)
                woken_names.append(name)
        if woken_names:
            for row in queue.file.rows(kind='recording_rating', names=woken_names):
                loaded[row['capture_id']] = row

    rows = list(loaded.values())
    cursor = getattr(queue, '_rating_delivery_cursor', 0)
    rows.sort(key=lambda row: (row['sequence'] <= cursor, row['sequence']))
    for row in rows[:limit]:
        queue._rating_delivery_cursor = row['sequence']
        if store.activity_paused:
            break
        if not row.get('frontend_applied'):
            continue
        data, account = row['body']['data'], row['account_id']
        recording = store.tracks.resolve_recording(data['recording_id']) if data['recording_id'] is not None else None
        videos = [video for video in data['videos']
                  if latest.get((account, video)) == row['capture_id']
                  and (data['recording_id'] is None or recording is not None
                       and store.tracks.recording_for_source(video) == recording)
                  and (store.tracks.item_rating(account, video) or {}).get('status') == data['status']]
        if account is None or not any(item.id == account for item in store.accounts.get_accounts()):
            videos = []
        client = clients.get(account)
        try:
            if not row.get('projected'):
                attribute(store, row)
                queue.file.mark_projected(row)
        except (fao.FileChanged, WorkBudgetExceeded):
            continue
        except Exception:
            if provider_cooldown > 0:
                deferred[row['capture_id']] = {
                    'account_id': account,
                    'videos': tuple(data['videos']),
                    'waiting_client': False,
                    'retry_at': time.monotonic() + provider_cooldown,
                }
            logger.warning('Rating delivery retained: capture=%s', row['capture_id'], exc_info=True)
            continue
        if videos and client is None:
            if provider_cooldown > 0:
                deferred[row['capture_id']] = {
                    'account_id': account,
                    'videos': tuple(data['videos']),
                    'waiting_client': True,
                    'retry_at': 0.0,
                }
            continue
        try:
            for video in videos:
                confirm_rating(client, video, data['status'])
                # A later click may have arrived during the provider call.
                newer = any(candidate['sequence'] > row['sequence'] and candidate['account_id'] == account
                            and video in candidate['body']['data']['videos']
                            for candidate in queue.file.rows(kind='recording_rating'))
                if mirror is not None and not newer:
                    context = data.get('playback')
                    same_playback = (isinstance(context, dict) and context.get('account_id') == account
                                     and context.get('video_id') == video)
                    playlist = context.get('playlist') if same_playback else None
                    queue_index = context.get('queue_index') if same_playback else None
                    mirror(video, data['status'], account, data.get('advance', False),
                           playlist=playlist, queue_index=queue_index)
        except Exception:
            if provider_cooldown > 0:
                deferred[row['capture_id']] = {
                    'account_id': account,
                    'videos': tuple(data['videos']),
                    'waiting_client': False,
                    'retry_at': time.monotonic() + provider_cooldown,
                }
            logger.warning('Rating delivery retained: capture=%s', row['capture_id'], exc_info=True)
            continue
        deferred.pop(row['capture_id'], None)
        queue.acknowledge(row['capture_id'])
        completed += 1
    if (has_more is not None and not store.activity_paused
            and any(row.get('frontend_applied') for row in rows[limit:])):
        has_more()
    return completed
