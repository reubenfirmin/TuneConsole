"""Direct single-playlist operations and cross-identity copy/move commands."""
from collections import Counter
import json
import logging

from yt_playlist.controllers.youtube.playlist_deletion import delete_backed_up, resume_pending_deletion
from yt_playlist.controllers.youtube.playlist_mutation import remove_remote, rename_remote, reorder_remote
from yt_playlist.controllers.youtube.playlist_positions import cancel_insertions, retry_insertions
from yt_playlist.controllers.youtube.playlist_snapshot import playlist_if_present, read_playlist
from yt_playlist.controllers.youtube.playlist_writes import (
    account_additions, add_items_resilient, observe_snapshot_sources, retain_addition_snapshot)
from yt_playlist.controllers.youtube.transfer import transfer_destination
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.library.cleanup_analysis import SYSTEM_PLAYLIST_IDS
from yt_playlist.library.executor import _MissingRequiredTracks, _verify_and_delete
from yt_playlist.library.playlist_backups import backup_playlist
from yt_playlist.library.playlist_catalog import fetch_song_duration
from yt_playlist.library.undo_capture import capture_copy
from yt_playlist.util.action_kinds import (
    ADD_TRACKS, DELETE_EMPTY, DELETE_PLAYLIST, MOVE_IDENTITY,
    REMOVE_LOCAL_PLAYLIST, REMOVE_TRACK, RENAME_PLAYLIST)
from yt_playlist.util.matching import track_artist
from yt_playlist.util.music_catalog import source_fields
from yt_playlist.util.retry import with_retry

logger = logging.getLogger(__name__)


def copy_or_move_playlist(store, playlist_id, target_account_id, source_client, target_client, now,
                          *, delete_source=False) -> dict:
    """Recreate a playlist under another identity (copy); optionally delete the original (move).

    Only exact playable YouTube sources enter the target YouTube copy. Every source
    occurrence, including a video the target rejects, stays in its local row.
    A move only deletes the source after fresh remote reads verify every required video.
    An incomplete or uncertain transfer stays a copy, with the source kept and an undoable action.
    """
    src = store.playlists.get_playlist(playlist_id)
    if src is None:
        raise ValueError("playlist no longer exists")
    if src.account_id == target_account_id:
        raise ValueError("the source and target identity are the same")
    projected, source_count = store.youtube.transfer_projection(playlist_id)
    if not projected:
        raise ActionInputError('playlist_transfer_no_exact_tracks')
    db_pid, attempt, create_remote = store.playlists.prepare_transfer_copy(
        playlist_id, target_account_id, src.title, now, projected)
    video_ids = [item['video_id'] for item in attempt['projection']]
    unresolved = source_count - len(projected)
    new_pid, description, addition = transfer_destination(
        store.youtube, db_pid, target_client, src.title, video_ids, attempt, create_remote)
    added, skipped = addition.added, addition.skipped
    undo = capture_copy(target_client, new_pid, target_account_id,
                      [v for v in video_ids if v not in skipped],
                      title=src.title, description=description, addition=addition)
    # The constrained readback supplies the mirror baseline. If it is missing,
    # keep the full local copy and stop remote writes until the transfer is resolved.
    db_pid = store.playlists.publish_transfer_copy(
        db_pid, target_account_id, new_pid, attempt['marker'], src.title, now, undo.get('post'),
        pending=bool(addition.failure))
    if addition.failure and addition.failure.snapshot is not None:
        # The transfer's local playlist already includes every source occurrence,
        # including local-only gaps. Enrich its sources without replacing membership
        # with the partial remote readback.
        observe_snapshot_sources(store, addition.failure.snapshot)
    if addition.failure:
        addition.failure.local_playlist_id = db_pid
        addition.failure.account_id = target_account_id
    deleted, delete_error, missing_required = False, None, None
    backups = []
    action_id = None

    def _record_move():
        nonlocal action_id
        params = json.dumps({"src_ytm": src.provider_playlist_id, "title": src.title,
                             "target_identity": target_account_id, "new_ytm": new_pid,
                             "deleted": deleted, "added": added, "skipped": len(skipped),
                             "unresolved": unresolved, "addition": addition.diagnostics(),
                             "partial": bool(addition.failure), "delete_error": delete_error,
                             "missing_required": missing_required,
                             "source_backup": backups[0] if backups else None})
        if action_id is None:
            action_id = store.actions.record_action(
                MOVE_IDENTITY, params, "{}", "executed", json.dumps(undo), now)
        else:
            action = store.actions.get_action(action_id)
            if action.status in ("executed", "delete_pending", "delete_failed"):
                store.actions.update_action(action_id, action.status, now, params_json=params)

    if delete_source and unresolved == 0 and not skipped and not addition.failure:
        _record_move()  # preserve destination recovery before beginning source deletion
        try:
            # Not every playlist is deletable (auto-generated/system playlists 400 here). The copy
            # already succeeded, so a failed delete must not strip the copy. Keep both and report.
            _verify_and_delete(store, playlist_id, source_client, target_client, new_pid, now,
                               retained_video_ids=video_ids, backups=backups,
                               action_id=action_id)
            deleted = True
        except Exception as e:  # noqa: BLE001
            logger.warning("move: keeping source %s: %s", src.provider_playlist_id, e)
            delete_error = str(e) or type(e).__name__
            if isinstance(e, _MissingRequiredTracks):
                missing_required = e.count
    _record_move()
    addition.finish()
    return {"added": added, "skipped": len(skipped), "unresolved": unresolved, "deleted": deleted,
            "title": src.title, "delete_error": delete_error}


def forget_empty_playlist(store, playlist_id, now, *, reason="user_requested") -> None:
    """Drop only an empty local membership, leaving YouTube and durable curation untouched."""
    pl = store.playlists.get_playlist(playlist_id)
    if pl is None:
        raise ActionInputError('playlist_missing')
    if pl.provider_playlist_id in SYSTEM_PLAYLIST_IDS:
        raise ActionInputError('playlist_system_removal')
    store.playlists.remove_playlist(playlist_id, require_empty=True)
    store.actions.record_action(
        REMOVE_LOCAL_PLAYLIST,
        json.dumps({"ytm": pl.provider_playlist_id, "title": pl.title, "reason": reason}),
        "{}", "executed", "{}", now)


def delete_empty_playlist(store, playlist_id, client, now) -> str | None:
    """Delete only after a fresh remote read confirms emptiness; back up and prune the row.

    Some empty playlists fail to parse, but that failure cannot prove emptiness: the same failure
    can hide newly added tracks. Cached track counts never authorize deletion after a failed read.
    An explicit remote 404 only removes an empty local entry, without a remote write or backup.
    """
    pl = store.playlists.get_playlist(playlist_id)
    if pl is None:
        raise ActionInputError('playlist_missing')
    if pl.provider_playlist_id in SYSTEM_PLAYLIST_IDS:
        raise ActionInputError('playlist_system_removal')
    resumed = resume_pending_deletion(store, pl, client, now)
    if resumed is not None:
        return resumed
    try:
        snapshot = with_retry(lambda: playlist_if_present(client, pl.provider_playlist_id))
    except Exception as exc:
        raise ValueError(f"Couldn't confirm “{pl.title}” is empty on YouTube. "
                         "Re-sync and try again. Nothing was changed.") from exc
    if snapshot is None:
        forget_empty_playlist(store, playlist_id, now, reason="remote_missing")
        return None
    if snapshot["tracks"]:
        raise ActionInputError('playlist_not_empty')
    backup_path = backup_playlist(store, playlist_id, now, client, snapshot=snapshot)
    logger.warning("deleting empty playlist %s (backup at %s)", pl.provider_playlist_id, backup_path)
    delete_backed_up(store, pl, client, backup_path, now, kind=DELETE_EMPTY)
    return backup_path


def delete_playlist(store, playlist_id, client, now) -> str:
    """Delete a playlist outright (any size). Backs up first, prunes the row, records an undoable action.

    Unlike delete_empty_playlist, this does not require the playlist to be empty. It's the
    Playlists-tab bulk delete. System playlists are refused by backup_playlist.
    """
    pl = store.playlists.get_playlist(playlist_id)
    if pl is None:
        raise ValueError("playlist no longer exists")
    resumed = resume_pending_deletion(store, pl, client, now, recheck_failed=True)
    if resumed is not None:
        return resumed
    backup_path = backup_playlist(store, playlist_id, now, client)
    logger.warning("deleting playlist %s (backup at %s)", pl.provider_playlist_id, backup_path)
    delete_backed_up(store, pl, client, backup_path, now, kind=DELETE_PLAYLIST)
    return backup_path


def add_tracks_to_playlist(store, playlist_id, tracks, client, now, after_video_id=None, *,
                           prior_tracks=None, allow_version_conflict=False, suggestion=False) -> dict:
    """Append the given tracks (full metadata dicts) to an existing playlist on YouTube, then seed
    the store directly from what we added (no racing read-back). When `after_video_id` is an existing
    track, the freshly-added tracks are then slotted just below it (preserving their order) rather than
    left at the end. Returns counts."""
    pl = store.playlists.get_playlist(playlist_id)
    if pl is None:
        raise ActionInputError('playlist_missing')
    if pl.provider_playlist_id in SYSTEM_PLAYLIST_IDS:
        raise ActionInputError('playlist_regular_required')
    items = [t for t in tracks if t.get("videoId")]
    if not items:
        raise ActionInputError('playlist_tracks_required')
    if after_video_id and store.charts.playlist_track_detail(playlist_id, after_video_id) is None:
        raise ActionInputError('playlist_song_missing')
    if not allow_version_conflict and callable(policy := getattr(store.tracks, 'version_policy', None)):
        from yt_playlist.util.version_policy import VersionSelection
        current = policy()
        if current['confirmed_memberships']:
            videos = [t['videoId'] for t in items]
            keys = store.tracks.identity_keys_for_videos(videos)
            if any(key in current['confirmed_memberships'] for key in keys.values()):
                if prior_tracks is None:
                    prior_tracks = read_playlist(client, pl.provider_playlist_id)['tracks']
                present = {t['videoId'] for t in prior_tracks}
                existing = store.tracks.identity_keys_for_videos(present)
                selection = VersionSelection(current, existing=existing.values())
                if any(not selection.take(keys.get(video)) for video in dict.fromkeys(videos) if video not in present):
                    raise ActionInputError('version_destination_changed' if suggestion else 'version_conflict')
    handles = {}
    addition = account_additions(add_items_resilient, client, pl.provider_playlist_id,
                                 [t["videoId"] for t in items], set_video_ids=handles,
                                 prior_tracks=prior_tracks)
    added, skipped = addition.added, addition.skipped
    confirmed = Counter(addition.confirmed)
    existing = store.playlists.get_playlist_track_ids(playlist_id)
    new_ids, titles = [], []
    for t in items:
        if not confirmed[t["videoId"]]:
            continue
        confirmed[t["videoId"]] -= 1
        # The track time may be missing (search often omits it). Fetch it now, but only for the
        # handful of tracks actually being added, so the playlist row shows a real duration (#26).
        dur = t.get("duration")
        if dur is None:
            dur = fetch_song_duration(client, t["videoId"])
        fields = source_fields(t)
        fields['duration_s'] = fields['duration_s'] or dur
        new_ids.append(store.tracks.upsert_track(
            t["videoId"], t.get("title", ""), t.get("artist") or track_artist(t),
            **fields, thumbnail=t.get("thumbnail")))
        titles.append(t.get("title", ""))
    # Show the requested order immediately, but retain a durable pending move until YouTube confirms.
    new_occurrences = new_ids
    insert_at = len(existing)
    if after_video_id:
        anchor_tid = store.tracks.track_ids_for_videos([after_video_id]).get(after_video_id)
        if anchor_tid in existing:
            insert_at = existing.index(anchor_tid) + 1
    combined = existing[:insert_at] + new_occurrences + existing[insert_at:]
    store.playlists.set_playlist_tracks(playlist_id, combined)
    store.playlists.set_playlist_track_count(playlist_id, len(combined), now)
    store.playlists.ensure_playlist_thumbnail(playlist_id)
    retain_addition_snapshot(store, playlist_id, addition, now)
    position_plan = {}
    if after_video_id and new_occurrences and not addition.failure:
        tmap = store.tracks.track_ids_for_videos([t["videoId"] for t in items])
        video_ids = [t["videoId"] for t in items if t["videoId"] in confirmed
                     and tmap.get(t["videoId"]) in new_occurrences]
        position_plan = {"playlist_id": playlist_id, "after_video_id": after_video_id,
                         "video_ids": list(dict.fromkeys(video_ids)), "set_video_ids": handles}
    store.actions.record_action(ADD_TRACKS,
                        json.dumps({"playlist": pl.title, "added": added, "titles": titles,
                                    "partial": bool(addition.failure), "skipped": len(skipped),
                                    "addition": addition.diagnostics()}),
                        json.dumps(position_plan), "pending" if position_plan else "executed",
                        json.dumps({"addition": addition.diagnostics(),
                            "snapshot": addition.failure.snapshot if addition.failure else None}), now)
    addition.finish()
    pending = retry_insertions(store, playlist_id, client, now) if position_plan else 0
    return {"added": added, "skipped": len(skipped), "count": len(combined), "position_pending": pending}


def rename_playlist(store, playlist_id, title, client, now) -> dict:
    """Rename a playlist on YouTube and in the store."""
    pl = store.playlists.get_playlist(playlist_id)
    if pl is None:
        raise ActionInputError('playlist_missing')
    if pl.provider_playlist_id in SYSTEM_PLAYLIST_IDS:
        raise ActionInputError('playlist_regular_required')
    title = (title or "").strip()
    if not title:
        raise ActionInputError('playlist_name_required')
    rename_remote(client, pl.provider_playlist_id, title)
    store.playlists.set_playlist_title(playlist_id, title, now)
    store.actions.record_action(RENAME_PLAYLIST,
                        json.dumps({"from": pl.title, "to": title}), "{}", "executed", "{}", now)
    return {"title": title}


def remove_track(store, playlist_id, video_id, client, now) -> dict:
    """Remove a single track from a real playlist (YouTube + store). Liked Music is handled upstream
    by LikedMusic.remove (an unlike), so by here a system playlist is always a hard error."""
    pl = store.playlists.get_playlist(playlist_id)
    if pl is None:
        raise ActionInputError('playlist_missing')
    if pl.provider_playlist_id in SYSTEM_PLAYLIST_IDS:
        raise ActionInputError('playlist_regular_required')
    verified_snapshot = remove_remote(client, pl.provider_playlist_id, video_id)
    cancel_insertions(store, playlist_id, now)
    store.youtube.accept_confirmed_remote_edit(playlist_id, verified_snapshot)
    ids = store.playlists.get_playlist_track_ids(playlist_id)
    store.actions.record_action(REMOVE_TRACK,
                        json.dumps({"playlist": pl.title, "video_id": video_id}),
                        "{}", "executed", "{}", now)
    return {"count": len(ids)}


def reorder_track(store, playlist_id, video_id, before_video_id, client, now) -> dict:
    """Move `video_id` so it sits just before `before_video_id` (or to the end if that's empty),
    on YouTube and in the store. One move per call. Matches a single drag-and-drop."""
    pl = store.playlists.get_playlist(playlist_id)
    if pl is None:
        raise ValueError("playlist no longer exists")
    if pl.provider_playlist_id in SYSTEM_PLAYLIST_IDS:
        raise ValueError("can't reorder a system playlist")
    if not video_id or video_id == before_video_id:
        return {"ok": True}
    snapshot = reorder_remote(client, pl.provider_playlist_id, video_id, before_video_id)
    cancel_insertions(store, playlist_id, now)
    store.youtube.accept_confirmed_remote_edit(playlist_id, snapshot)
    return {"ok": True}
