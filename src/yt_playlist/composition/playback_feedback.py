"""FIFO local updates followed by independently scheduled durable worker jobs."""
from itertools import islice

from yt_playlist.core.playback_inbox import capture, inbox
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.util.music_catalog import source_fields

def record_next(store, identity, video, position, duration, playlist, now, *, rating_advance=False):
    body = {'kind': 'next', 'videoId': video, 'position': position,
            'duration': duration, 'playlist': playlist}
    if rating_advance:
        body['ratingAdvance'] = True
    capture(store, 'player', identity, body, now)


def _prepare(store, row):
    """Admit catalog inputs, whose retained metadata requires its own commits."""
    body, now = row['body'], row['observed_at']
    if row['kind'] == 'live':
        from yt_playlist.controllers.playback_observations import Observation
        from yt_playlist.composition.playback_composition import observations
        projector = observations(store)
        return {**row, 'live_subject': projector.live_subject(body, now),
                'live_context': projector.live_context(Observation('live', row['account_id'], body, now))}
    return row


def _apply(store, row):
    """Project one observation before the controller records its receipt."""
    from yt_playlist.library import rating_projection
    body, identity, now = row['body'], row['account_id'], row['observed_at']
    if row['kind'] == 'rating':
        context = body.get('playback') or {}
        rating_projection.record_confirmed(store, identity, body['video_id'], body['status'], now,
                                           playlist=context.get('playlist'), capture_id=row['capture_id'])
        return True
    from yt_playlist.controllers.playback_observations import Observation
    from yt_playlist.composition.playback_composition import observations
    observation = Observation(row['kind'], identity, body, now)
    projector = observations(store, in_projection=True)
    if row['kind'] == 'player':
        return projector.project(observation, capture_id=row['capture_id'], attribute=False)
    return projector.project_live(observation, row['live_subject'], row['live_context'],
                                   inline_analytics=True, attribute=False)


def _attribute(store, row, result, *, rating_confirmed):
    """Worker attribution may read/write files; only its SQL publishers finalize."""
    from yt_playlist.controllers.playback_observations import player_projection
    from yt_playlist.composition.choice_composition import playback
    body, account, now = row['body'], row['account_id'], row['observed_at']
    if row['kind'] in {'live', 'player'}:
        from yt_playlist.library.playback_context import validated_body
        body = validated_body(store, body, account)
    if row['kind'] == 'rating' and (acquisition := body.get('acquisition')) is not None:
        store.tracks.upsert_track(body['video_id'], acquisition['title'], acquisition['artist'],
                                  **source_fields(acquisition), created_at=now)
        # The rating was projected before this song joined the Library; a like
        # that is still current now admits it to Liked Music.
        _admit_like(store, account, body['video_id'])
    if row['kind'] == 'rating' and body['status'] == 'LIKE':
        acquisition = body.get('acquisition')
        _record_save(store, row, acquisition)
    if row['kind'] == 'rating' and rating_confirmed is not None:
        rating_confirmed()
    if row['kind'] == 'rating' and (context := body.get('playback')) is not None:
        playback(store, synchronous=True).save_rating(account, context['playlist'], body['video_id'],
                                                      row['capture_id'], context['at'], now, status=body['status'])
    elif row['kind'] == 'live':
        if result:
            store.history.publish_listen_progress(now, now, live=True)
            playback(store, synchronous=True).record(body, now, account_id=account)
        if (rating_confirmed is not None and body.get('metadataVerified') is not False
                and body.get('videoId') and (body.get('likeStatus') or '').strip() in {'LIKE', 'DISLIKE'}):
            rating_confirmed()
    elif row['kind'] == 'player':
        event = player_projection(body)
        # The player can announce a change before its rating transaction commits.
        # Readers can now see the confirmed recording rating, even if attribution waits.
        if event['rating'] is not None and rating_confirmed is not None:
            rating_confirmed()
        if event['video'] and (event['exit'] or (result and event['rating'] is not None)):
            event_id = store.player_events.event_for_capture(account, now, row['capture_id'])
            if event_id is not None:
                choices = playback(store, synchronous=True)
                playlist = event['playlist']
                if event['exit']:
                    choices.observe(account, playlist, event['video'], event['kind'],
                                    event['position'], event['duration'], event_id, now)
                else:
                    choices.observe_rating(account, playlist, event['video'], event_id,
                                           event['payload'].get('requestedAt'), now, event['rating'])
    if row['kind'] == 'live':
        store.command_hooks.playback_started(video_id=body.get('videoId'), at=now,
                                       account_id=account, body=body)
    elif row['kind'] == 'player':
        if event['kind'] in {'state', 'tick'}:
            store.command_hooks.playback_state(video_id=event['video'], at=now, account_id=account, body=body)
        elif event['exit']:
            store.command_hooks.playback_exit(video_id=event['video'], at=now, account_id=account,
                body=body, kind=event['kind'], position=event['position'], duration=event['duration'])


@finalizer
def _admit_like(store, account, video):
    with store._lock:
        if (store.tracks.item_rating(account, video) or {}).get('status') == 'LIKE':
            store.playlists.set_song_liked(account, video, True)


@finalizer
def _record_save(store, row, acquisition):
    from yt_playlist.rec import measurement
    measurement.project_action(store, 'save', row['observed_at'], video_id=row['body']['video_id'],
        keys=[acquisition['identity_key']] if acquisition else (), event_id=row['capture_id'])


FRONTEND_KINDS = {'rating', 'recording_rating', 'local_rating'}


def _quick_update(row):
    """Only bounded local state changes belong in the frontend FIFO."""
    # Playback, duration and catalog observations are background evidence.
    # Explicit ratings alone need an immediate shared control state.
    return row['kind'] in FRONTEND_KINDS


def apply_frontend(store, *, limit=8, names=None):
    """Apply quick updates in arrival order and leave slow work as durable jobs."""
    repository = store.playback_feedback
    with repository.replaying(frontend=True) as admitted:
        if not admitted:
            return 0
        completed = 0
        queue = repository.queue
        if store.activity_paused:
            return 0
        # One listing is the snapshot: later appends wait for the next pass.
        if names is None:
            names = queue.file.names()
        through = int(names[-1][:20]) if names else 0
        rows = queue.file.rows(ordered=True, after=queue.frontend_sequence,
                               through=through, kinds=FRONTEND_KINDS, names=names)
        for row in islice(rows, limit):
            if store.activity_paused:
                return completed
            if row.get('frontend_applied') or row.get('projected'):
                queue.frontend_sequence = row['sequence']
                completed += 1
                continue
            if row['kind'] == 'recording_rating':
                from yt_playlist.library.rating_actions import project
                project(store, row)
            elif row['kind'] == 'rating':
                result = repository.apply_observation(row, lambda store, row: row, _apply)
                if result is None:
                    return completed
            else:
                from yt_playlist.library.observation_projection import apply
                apply(store, row)
            # The worker must know whether the local update committed.
            queue.file.mark_frontend_applied(row)
            queue.frontend_sequence = row['sequence']
            completed += 1
        if completed < limit:
            # Worker-only records need no frontend payload read. The visible
            # watermark keeps a concurrent append for the following pass.
            advanced = through > queue.frontend_sequence
            queue.frontend_sequence = max(queue.frontend_sequence, through)
            return completed or int(advanced)
        return completed


def drain(store, *, limit=8, rating_confirmed=None):
    """Process retained jobs on a worker; short writes use the sole SQL writer."""
    repository = store.playback_feedback
    names = repository.queue.file.names()
    apply_frontend(store, limit=limit, names=names)
    with repository.replaying() as admitted:
        if not admitted:
            return 0
        completed = 0
        pending = repository.observations(names)
        for _ in range(limit):
            if store.activity_paused:
                break
            row = next(pending, None)
            if row is None or row['sequence'] > repository.queue.frontend_sequence:
                break
            if _quick_update(row) and not row.get('frontend_applied'):
                break
            if row['kind'] in {'rating', 'player', 'live'}:
                result = repository.apply_observation(row, _prepare, _apply)
                if result is None or store.activity_paused:
                    break
                _attribute(store, row, result, rating_confirmed=rating_confirmed)
            elif not _quick_update(row):
                from yt_playlist.library.observation_projection import apply
                apply(store, row)
            if row['kind'] == 'local_listen':
                event = store.history.repository.local_listen_event(row['body']['data']['capture'])
                if event is not None:
                    store.history.publish_listen_progress(row['observed_at'], event['played_at'])
            if store.activity_paused:
                break
            # A retained receipt makes a failed acknowledgement safe to retry.
            repository.acknowledge_observation(row)
            completed += 1
        return completed


