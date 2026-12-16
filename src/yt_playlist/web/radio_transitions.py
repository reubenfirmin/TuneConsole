"""Playback slot binding, rotation, source transitions, resume, and replay."""
import logging
import time

from yt_playlist.controllers.youtube.playback import QueueDelivery
from yt_playlist.core import radio_journal
from yt_playlist.core.activity import WorkClosing, cancellable_work, check_stopping

logger = logging.getLogger(__name__)


def delivery_for_session(radio, s):
    def _observed_videos():
        with radio.lock:
            observed = getattr(s, 'observed_slot_videos', None)
            return dict(observed) if observed else {}

    with radio.lock:
        seed = (s.seed_video_id, s.seed_playback_id) if s.seed_playback_id else None
        intent = s.playback_intent
        if s.delivery is None or s.delivery.intent != intent or s.delivery.seed != seed:
            s.delivery = QueueDelivery(s.local_id, intent, seed,
                lambda: radio.session is s and radio._is_current(s) and s.playback_intent == intent,
                observed_videos=_observed_videos)
        return s.delivery


def handle_playback_ended(radio, **event):
    with radio.lock:
        s = radio.session
        if not radio._is_current(s):
            return False
        delivery, position = radio._delivery(s), s.position
    return radio.playback.ended(delivery, position, **event)


def bind_playback(radio, playlist_id, occurrence_id, video_id, playback_id, intent):
    """Bind an explicit saved-occurrence Play to its existing app job."""
    with radio.lock:
        s = radio.session
        if s is None or s.local_id != playlist_id or s.stop.is_set() or s.stopped_by_user:
            return False
    occurrence = radio.ctx.store.playlists.device_playlist_entry(playlist_id, occurrence_id)
    if (occurrence is None or radio.ctx.store.tracks.recording_for_source(video_id)
            != occurrence['recording_id']):
        return False
    with radio.lock:
        if (s is not radio.session or s.stop.is_set() or s.stopped_by_user
                or not radio.ctx.bridge.playback_intent_current(intent)):
            return False
        s.playback_intent = intent
        s.seed_video_id, s.seed_playback_id = video_id, playback_id
        s.last_rotation_at = time.monotonic()
    # These independent jobs only persist app intent and publish the saved
    # desired queue. The normal app slot event still owns rotation/refill.
    radio.work.submit(radio._persist, s)
    radio.playback.schedule(radio._delivery(s))
    return True


def rotate_recording(radio, episode_id, occurrence_id, *, forward_only=False, observed_at=None, ending=None):
    """React to an app queue slot change, never to a provider contract."""
    with radio.lock:
        s = radio.session
        if s is None or s.episode_id != episode_id or not radio._is_current(s):
            return {'ok': False}
    # Read membership without the state lock. A checkpoint finalizer owns
    # the database before acquiring that lock; reversing the order here
    # would deadlock direct callers against a completed stream publication.
    playlist = radio.ctx.store.playlists.device_playlist(s.local_id)
    rows = playlist['entries'] if playlist else ()
    index = next((i for i, row in enumerate(rows) if row['id'] == occurrence_id), None)
    group = radio.ctx.store.radio_catalog.recording_group(rows[index]['recording_id']) if index is not None else None
    with radio.lock:
        if (s is not radio.session or not radio._is_current(s) or index is None
                or index >= len(s.tracks)
                or s.tracks[index].get('recording_id') != rows[index]['recording_id']):
            return {'ok': False}
        if observed_at is not None and getattr(s, 'last_rotation_at', 0.0) > 0 and observed_at <= s.last_rotation_at:
            return {'ok': True, 'changed': False}
        if index == s.position or (forward_only and index <= s.position):
            return {'ok': True, 'changed': False}
        if ending:
            radio_journal.finish(s.journal, at=radio.ctx.now_fn(), **ending)
        radio.recordings.rotate(s, occurrence_id, index=index)
        track = s.tracks[index]
        if not radio_journal.has_visit(s.journal, occurrence_id):
            radio_journal.slot(s.journal, track, occurrence_id, s.starts[track['key']], group=group)
        s.last_rotation_at = time.monotonic()
    # Scheduling is fast. Saved-playlist appends and stream calculations
    # run on coordinator readers with short writer finalizers. The active
    # stream retains its identity; existing policy handles staggered expiry.
    radio.queue.prepare(s)
    radio._ensure_monitor(s, feedback=True, metadata=True)
    radio.work.submit(radio._save_recording_progress, s).add_done_callback(
        radio._recording_progress_finished)
    radio._notify_ui(playback=True)
    return {'ok': True, 'changed': True}


def save_recording_progress(radio, s):
    with radio.lock:
        if s is not radio.session or not radio._is_current(s):
            return
    radio._persist(s)
    radio._wake(s)


def end_occurrence(radio, s, index, occurrence_id, unplayed, ending):
    track = s.tracks[index]
    now = radio.ctx.now_fn()
    if unplayed and not track.get('unplayed') and not any(t['key'] == track['key'] for t in s.heard):
        track['unplayed'] = True
        s.journal.append(dict(kind='failure', at=now, recording=track['recording_id'],
                              occurrence=occurrence_id, exit='failed'))
        return True
    if ending:
        radio_journal.finish(s.journal, occurrence_id, now, **ending, track=track)
    return False


def prepared_recording_transition(radio, episode_id, occurrence_id, *, unplayed, unplayed_reason, ending):
    with radio.lock:
        s = radio.session
        if s is None:
            return None  # Rejoining the saved session belongs to the worker.
        if s.episode_id != episode_id or not radio._is_current(s):
            return {'ok': False, 'entries': []}
        if unplayed and unplayed_reason not in {
                'media_decode', 'media_unsupported', 'youtube_unplayable',
                'Radio occurrence has no playable source'}:
            logger.info('Radio continuation rejected: unsupported unplayed reason '
                        'episode=%s occurrence=%s reason=%r', episode_id, occurrence_id, unplayed_reason)
            return {'ok': False, 'entries': []}
        local_id = s.local_id
    # Read membership without the state lock. A checkpoint finalizer owns
    # the database before acquiring that lock; reversing the order here
    # deadlocks direct callers against a completed stream publication.
    playlist = radio.ctx.store.playlists.device_playlist(local_id)
    rows = playlist['entries'] if playlist else []
    index = next((i for i, row in enumerate(rows) if row['id'] == occurrence_id), None)
    if index is None or index + 1 >= len(rows):
        return None
    entries = radio.recordings.entries(s, position=index + 1, count=1)
    schedule_unplayed = False
    with radio.lock:
        if s is not radio.session or not radio._is_current(s):
            return {'ok': False, 'entries': []}
        if [track['key'] for track in s.tracks] != [row['identity_key'] for row in rows]:
            return None
        if unplayed:
            if (index >= len(s.tracks)
                    or s.tracks[index].get('recording_id') != rows[index]['recording_id']):
                return None
        schedule_unplayed = radio._end_occurrence(s, index, occurrence_id, unplayed, ending)
    if schedule_unplayed:
        radio.queue.prepare(s)
        radio.work.submit(radio._save_recording_progress, s).add_done_callback(
            radio._recording_progress_finished)
        radio._notify_ui(playback=True)
    radio._ensure_monitor(s, feedback=True, metadata=True)
    return {'ok': True, 'entries': entries}


def recording_transition(radio, episode_id, occurrence_id, *, advance, unplayed=False,
                         unplayed_reason=None, ending=None):
    """Serve the saved successor for an app-owned source transition."""
    if not advance:
        raise ValueError('Queue rotation belongs to rotate_recording')
    # Serve an already-committed successor without waiting behind the
    # planner's operation lock or a coordinator turn.
    prepared = radio._prepared_recording_transition(
        episode_id, occurrence_id, unplayed=unplayed, unplayed_reason=unplayed_reason, ending=ending)
    if prepared is not None:
        return prepared
    if radio.session is None:
        radio.join()
    if unplayed and unplayed_reason not in {
            'media_decode', 'media_unsupported', 'youtube_unplayable',
            'Radio occurrence has no playable source'}:
        logger.info('Radio continuation rejected: unsupported unplayed reason '
                    'episode=%s occurrence=%s reason=%r', episode_id, occurrence_id, unplayed_reason)
        return {'ok': False, 'entries': []}
    # Read playlist membership and catalog details outside radio.operation so
    # direct callers never invert lock order against @finalizer methods that
    # hold the database writer lock before acquiring radio.operation.
    for _ in range(3):
        with radio.lock:
            s = radio.session
            if not s or s.episode_id != episode_id or not radio._is_current(s):
                return {'ok': False, 'entries': []}
            local_id = s.local_id
            current_keys = [track['key'] for track in s.tracks]
        playlist = radio.ctx.store.playlists.device_playlist(local_id)
        if playlist is None:
            return {'ok': False, 'entries': []}
        rows = playlist['entries']
        index = next((i for i, row in enumerate(rows) if row['id'] == occurrence_id), None)
        if index is None:
            logger.debug('Radio occurrence no longer available: occurrence=%s', occurrence_id)
            return {'ok': False, 'entries': []}
        row_keys = [row['identity_key'] for row in rows]
        details = (radio.ctx.store.radio_catalog.recording_details(row_keys)
                   if row_keys != current_keys else None)
        entries = (radio.recordings.entries(s, position=index + 1, count=1, playlist=playlist)
                   if index + 1 < len(rows) else None)
        retry = False
        pending = False
        marked_unplayed = False
        retained = None
        with radio.operation, radio.lock:
            if s is not radio.session or s.episode_id != episode_id or not radio._is_current(s):
                return {'ok': False, 'entries': []}
            if [track['key'] for track in s.tracks] != row_keys:
                if details is None:
                    retry = True
                else:
                    radio.recordings.apply_reconciled(s, playlist, details, retain=False)
                    retained = (s.candidates, list(s.tracks))
            if not retry:
                if index >= len(s.tracks):
                    logger.debug('Radio occurrence no longer available: occurrence=%s', occurrence_id)
                    return {'ok': False, 'entries': []}
                marked_unplayed = radio._end_occurrence(s, index, occurrence_id, unplayed, ending)
                if index + 1 < len(s.tracks):
                    if entries is None:
                        retry = True
                else:
                    pending = True
        if retained is not None:
            # Candidate hydration can read musical profiles from SQLite; run
            # it outside radio.operation and radio.lock to preserve lock order.
            retained[0].retain(retained[1])
        if retry:
            continue
        if pending:
            radio.queue.prepare(s)
            return {'ok': False, 'entries': []}
        if marked_unplayed:
            radio.queue.prepare(s)
            radio.work.submit(radio._save_recording_progress, s).add_done_callback(
                radio._recording_progress_finished)
            radio._notify_ui(playback=True)
        radio._ensure_monitor(s, feedback=True, metadata=True)
        return {'ok': True, 'entries': entries}
    return {'ok': False, 'entries': []}


def recording_resume(radio, playlist_id, episode_id, position):
    if radio.session is None:
        radio.join()
    with radio.lock:
        s = radio.session
        if (not s or not radio._is_current(s) or s.episode_id != episode_id
                or s.local_id != playlist_id or not 0 <= position <= s.furthest):
            return {'ok': False}
    # Resolve playlist entries outside radio.operation to preserve lock order
    # against @finalizer methods (store._lock -> radio.operation).
    try:
        entries = radio.recordings.entries(s, position=position)
    except ValueError:
        logger.debug('Radio playlist no longer available during resume', exc_info=True)
        return {'ok': False}
    status = radio.status()
    with radio.lock:
        if (s is not radio.session or not radio._is_current(s)
                or s.episode_id != episode_id or s.local_id != playlist_id
                or not 0 <= position <= s.furthest):
            return {'ok': False}
        s.last_rotation_at = time.monotonic()
        s.journal.append(dict(kind='replay', at=radio.ctx.now_fn(),
                              recording=s.tracks[position]['recording_id']))
    radio._ensure_monitor(s, feedback=True, metadata=True)
    return {'ok': True, **status, 'entries': entries}


def replay_start(radio, launch):
    """Read the original result without reserving playback command order."""
    try:
        with cancellable_work(launch.cancelled.is_set):
            while not launch.finished.wait(.05):
                check_stopping()
    except WorkClosing:
        return {'ok': False, 'reason': 'Stopped during start.', **radio.status()}
    result = radio.launch_result(launch.launch_id)
    result.pop('pending', None)
    return {**result, 'joined': bool(result.get('ok'))}


def reserve_launch(radio, launch, session):
    with cancellable_work(launch.cancelled.is_set):
        reserved = radio.persistence.reserve_launch(launch.launch_id, session.episode_id)
        if reserved and launch.launch_id is not None:
            with radio.lock:
                radio.launch_receipts[launch.launch_id] = session.episode_id
                radio.launch_receipts.move_to_end(launch.launch_id)
                while len(radio.launch_receipts) > 128:
                    radio.launch_receipts.popitem(last=False)
    return reserved
