"""Verified, ordered playlist writes, independent of HTTP and radio session state."""
from dataclasses import dataclass
from typing import Literal

from yt_playlist.controllers.youtube.playlist_snapshot import read_playlist, validate_playlist
from yt_playlist.library.playlist_metadata import PROMOTED_DESCRIPTION
from yt_playlist.library.playlist_policy import missing_occurrences, excess_occurrences, occurrence_order
from yt_playlist.util.retry import with_retry


class PlaylistWriteUnconfirmed(ValueError):
    """An attempted write was rejected or could not be confirmed by readback."""


def mark_promoted(clients, playlist, logger):
    client = (clients or {}).get(playlist.account_id)
    if client:
        try:
            client.edit_playlist(playlist.provider_playlist_id, description=PROMOTED_DESCRIPTION)
        except Exception:
            logger.warning('promotion marker not confirmed: %s', playlist.provider_playlist_id, exc_info=True)


@dataclass(frozen=True)
class PlaylistResult:
    status: Literal["complete", "partial", "failed"]
    confirmed_vids: tuple | None      # None means the final remote state is unknown
    skipped: tuple = ()
    error: str | None = None

    @property
    def complete(self):
        return self.status == "complete"

    def diagnostics(self):
        return {"status": self.status, "skipped": list(self.skipped), "error": self.error}


def _read(client, playlist_id, *, saved_membership=False):
    detail = with_retry(lambda: client.get_playlist(playlist_id, limit=None))
    tracks = validate_playlist(detail)["tracks"]
    if saved_membership:
        # YouTube Music may offer a different playable source for a saved
        # occurrence. Mirror writes compare the saved membership, not that
        # temporary playback substitution.
        return [{**track, 'videoId': track.get('playlistVideoId') or track['videoId']}
                for track in tracks]
    return tracks


def mutation_status(result):
    """The two supported acknowledgement shapes; absent/unknown shapes require readback."""
    if isinstance(result, dict):
        if result.get("error"):
            return "STATUS_FAILED"
        result = result.get("status")
    if result is False:
        return "STATUS_FAILED"
    return result if isinstance(result, str) else None


def same_playlist_items(actual, expected):
    """Compare ordered occurrences, including every known playlist-scoped item handle."""
    return len(actual) == len(expected) and all(
        item["videoId"] == before["videoId"] and (
            not before.get("setVideoId") or item.get("setVideoId") == before["setVideoId"])
        for item, before in zip(actual, expected))


def confirm_playlist_write(write, read, matches, operation):
    """Issue a write once, then reconcile a missing/lost acknowledgement with one readback."""
    error = None
    try:
        result = write()
    except Exception as exc:
        error, result = exc, None
    status = mutation_status(result)
    if status == "STATUS_SUCCEEDED":
        return
    if status is not None:
        raise PlaylistWriteUnconfirmed(f"YouTube rejected a playlist {operation}. Re-sync before trying again.")
    try:
        confirmed = matches(read())
    except Exception as exc:
        raise PlaylistWriteUnconfirmed(f"YouTube did not confirm a playlist {operation}; its outcome is unconfirmed. "
                         "Re-sync before trying again; "
                         "the write was not retried.") from exc
    if not confirmed:
        raise PlaylistWriteUnconfirmed(f"YouTube did not confirm a playlist {operation}; its outcome is unconfirmed. "
                         "Re-sync before trying again; "
                         "the write was not retried.") from error


def apply_playlist_permutation(client, playlist_id, tracks, target, *, movable=None,
                               saved_membership=False, validate_target=lambda: None):
    """Execute a caller-built permutation of the current occurrence indices.

    Callers own membership and target construction, and verify their final ordering contract.
    ``movable`` restricts writes to selected occurrences without changing the full target order.
    An absent acknowledgement requires readback before advancing the working order; ambiguous
    writes are never retried with potentially stale handles.
    """
    target = list(target)
    order = list(range(len(tracks)))
    if sorted(target) != order:
        raise ValueError("Playlist target must contain each occurrence exactly once")
    movable = set(order) if movable is None else set(movable)
    if not movable <= set(order):
        raise ValueError("Movable playlist occurrences must belong to the current playlist")
    for index in range(len(target) - 1, -1, -1):
        item = target[index]
        if item not in movable:
            continue
        successor = target[index + 1] if index + 1 < len(target) else None
        position = order.index(item)
        if (successor is None and position == len(order) - 1) or (
                successor is not None and position + 1 < len(order) and order[position + 1] == successor):
            continue
        handle = tracks[item].get("setVideoId")
        following = tracks[successor].get("setVideoId") if successor is not None else None
        if not handle or (successor is not None and not following):
            raise ValueError("YouTube has not exposed playlist ordering handles. Retry to continue.")
        expected = [occurrence for occurrence in order if occurrence != item]
        expected.insert(expected.index(successor) if successor is not None else len(expected), item)
        validate_target()
        confirm_playlist_write(
            lambda: client.edit_playlist(playlist_id, moveItem=(handle, following)
                                         if successor is not None else handle),
            lambda: _read(client, playlist_id, saved_membership=saved_membership),
            lambda actual: same_playlist_items(actual, [tracks[occurrence] for occurrence in expected]),
            "position change")
        order = expected


def restore_playlist_sequence(client, playlist_id, desired_video_ids, *, saved_membership=False,
                              restore_missing=True, validate_target=lambda: None):
    """Restore exact playback IDs, order and repeated occurrences from an Undo snapshot.

    Unlike the radio queue's unique-song contract, recovery preserves occurrences. Positional
    writes use current setVideoId handles, and success always requires a complete readback.
    Mirrors delegate missing membership to the extension with ``restore_missing=False``.
    """
    desired = list(desired_video_ids)
    error = None
    try:
        tracks = _read(client, playlist_id, saved_membership=saved_membership)
        validate_target()
        if [track['videoId'] for track in tracks] == desired:
            return PlaylistResult('complete', tuple(desired))
        additions, duplicates = missing_occurrences(tracks, desired)
        if additions and not restore_missing:
            return PlaylistResult('partial', tuple(track['videoId'] for track in tracks))
        for start in range(0, len(additions), 100):
            validate_target()
            batch = additions[start:start + 100]
            # YouTube otherwise rejects a batch containing a repeated occurrence.
            if duplicates:
                client.add_playlist_items(playlist_id, batch, duplicates=True)
            else:
                client.add_playlist_items(playlist_id, batch)
        tracks = _read(client, playlist_id, saved_membership=saved_membership)
        validate_target()
        if [track['videoId'] for track in tracks] == desired:
            return PlaylistResult('complete', tuple(desired))
        extras = excess_occurrences(tracks, desired)
        if extras:
            validate_target()
            client.remove_playlist_items(playlist_id, extras)
        tracks = _read(client, playlist_id, saved_membership=saved_membership)
        validate_target()
        target = occurrence_order(tracks, desired)
        # Keep occurrences already in their target slots anchored, including
        # user additions between imported songs and repeated copies of a song.
        movable = {item for index, item in enumerate(target) if index != item}
        apply_playlist_permutation(client, playlist_id, tracks, target, movable=movable,
                                   saved_membership=saved_membership, validate_target=validate_target)
    except Exception as exc:
        error = str(exc) or type(exc).__name__
    try:
        confirmed = tuple(t["videoId"] for t in _read(client, playlist_id,
                                                     saved_membership=saved_membership))
    except Exception as exc:
        return PlaylistResult("failed", None, error=str(exc) or type(exc).__name__)
    if list(confirmed) == desired:
        return PlaylistResult("complete", confirmed)
    return PlaylistResult("partial", confirmed, error=error or
                          "YouTube did not restore the saved playlist order. Retry Undo to continue.")


def rename_remote(client, remote_id, title):
    confirm_playlist_write(
        lambda: client.edit_playlist(remote_id, title=title),
        lambda: read_playlist(client, remote_id),
        lambda detail: detail.get("title") == title, "rename")


def remove_remote(client, remote_id, video_id):
    snapshot = read_playlist(client, remote_id)
    tracks = snapshot["tracks"]
    index = next((i for i, track in enumerate(tracks) if track["videoId"] == video_id), None)
    if index is None or not tracks[index].get("setVideoId"):
        raise ValueError("track not found on YouTube (already removed?)")
    expected = tracks[:index] + tracks[index + 1:]
    verified_snapshot = None

    def _read_after_remove():
        nonlocal verified_snapshot
        verified_snapshot = read_playlist(client, remote_id)
        return verified_snapshot["tracks"]

    confirm_playlist_write(
        lambda: client.remove_playlist_items(remote_id, [tracks[index]]),
        _read_after_remove,
        lambda actual: same_playlist_items(actual, expected), "track removal")
    if verified_snapshot is None:
        verified_snapshot = {**snapshot, "tracks": expected, "trackCount": len(expected)}
    return verified_snapshot


def reorder_remote(client, remote_id, video_id, before_video_id):
    tracks = read_playlist(client, remote_id)["tracks"]
    moved = next((i for i, track in enumerate(tracks) if track["videoId"] == video_id), None)
    if moved is None:
        raise ValueError("track not found on YouTube")
    successor = next((i for i, track in enumerate(tracks) if track["videoId"] == before_video_id), None)
    if before_video_id and successor is None:
        raise ValueError("the requested destination track is not on YouTube. Re-sync before reordering")
    target = [i for i in range(len(tracks)) if i != moved]
    target.insert(target.index(successor) if successor is not None else len(target), moved)
    apply_playlist_permutation(client, remote_id, tracks, target, movable={moved})
    return read_playlist(client, remote_id)
