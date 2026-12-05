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
    with store._lock:
        from yt_playlist.library import command_hooks
        subscribed = source != 'sync' and command_hooks.interested(store, 'like', 'dislike')
        previous = {video: store.tracks.item_rating(account_id, video) for video in statuses} if subscribed else {}
        changed = store.tracks.record_item_ratings(account_id, statuses, source=source, now=now, **playback)
        retained = store.tracks.retained_rating_statuses(account_id, statuses,
            newer_than=now if source == 'sync' else None)
        for video_id, status in retained.items():
            store.playlists.set_song_liked(account_id, video_id, status == 'LIKE')
        reconcile_recordings(store, {store.tracks.identity_key_for_video(video) for video in retained})
        if subscribed:
            for video, status in statuses.items():
                if (status in {'LIKE', 'DISLIKE'} and retained.get(video) == status
                        and (previous[video] or {}).get('status') != status):
                    command_hooks.emit(store, status.lower(), video_id=video, at=now, account_id=account_id)
        return changed
