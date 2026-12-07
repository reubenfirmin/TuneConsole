"""Local rating projection, independent of remote writes and inbox replay."""
from yt_playlist.rec import graduation
from yt_playlist.core.worker_coordinator import finalizer


@finalizer
def record_confirmed(store, account_id, video_id, status, now, **playback):
    with store._lock:
        return record_observations(store, account_id, {video_id: status}, source='api', now=now, **playback)


@finalizer
def reconcile_recordings(store, keys):
    with store._lock:
        graduation.apply_ratings(store, store.tracks.recording_ratings(keys))


@finalizer
def record_observations(store, account_id, statuses, *, source, now, **playback):
    with store._lock, store.tracks.repository.rating_transaction():
        from yt_playlist.library import command_hooks
        subscribed = source != 'sync' and command_hooks.interested(store, 'like', 'dislike')
        previous = (store.tracks.repository.item_rating_inputs(account_id, statuses)[0]
                    if subscribed else {})
        changed = store.tracks.record_item_ratings(account_id, statuses, source=source, now=now, **playback)
        retained = store.tracks.retained_rating_statuses(account_id, statuses,
            newer_than=now if source == 'sync' else None)
        if source == 'api' and any(account.id == account_id and account.is_master
                                   for account in store.accounts.get_accounts()):
            current_ratings = store.tracks.repository.item_rating_inputs(account_id, statuses)[0]
            for video, status in statuses.items():
                rating = current_ratings.get(video)
                recording = store.tracks.recording_for_source(video)
                if (recording is not None and rating is not None
                        and rating['observed_at'] == now and rating['status'] == status
                        and store.tracks.repository.recording_device_rating(recording) is not None):
                    # A confirmed native action also replaces the earlier shared
                    # device action; other accounts retain their own contributions.
                    store.tracks.repository.rate_recording(recording, status, now)
        if retained:
            store.playlists.set_songs_liked(account_id, {video_id: status == 'LIKE'
                                                         for video_id, status in retained.items()})
            reconcile_recordings(store, set(store.tracks.identity_keys_for_videos(retained).values()))
        else:
            reconcile_recordings(store, set())
        if subscribed:
            for video, status in statuses.items():
                if (status in {'LIKE', 'DISLIKE'} and retained.get(video) == status
                        and (previous.get(video) or {}).get('status') != status):
                    command_hooks.emit(store, status.lower(), video_id=video, at=now, account_id=account_id)
        return changed
