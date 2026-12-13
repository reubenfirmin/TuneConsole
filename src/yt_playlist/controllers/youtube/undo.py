"""Verify remote playlist recovery and preserve uncertain writes across Undo retries."""
import logging

from yt_playlist.controllers.youtube.playlist_mutation import mutation_status, restore_playlist_sequence
from yt_playlist.controllers.youtube.playlist_snapshot import (
    http_status, playlist_if_present)
from yt_playlist.library.undo_conflicts import keeper_target, playlist_state

logger = logging.getLogger(__name__)


def existing_playlist(client, playlist_id):
    """Only an explicit remote 404 establishes absence; connection/parser failures do not."""
    try:
        return playlist_if_present(client, playlist_id)
    except Exception as exc:
        raise ValueError(f"Could not establish whether playlist {playlist_id} exists. "
                         "Reconnect YouTube Music and retry Undo.") from exc


def restore_sequence(client, playlist_id, target, step, save):
    """Persist the target before writes, and retain a verified partial state for a safe retry."""
    initial = existing_playlist(client, playlist_id)
    if initial is None:
        raise ValueError(f"Recovery playlist {playlist_id} is not available yet. Retry Undo to check again.")
    if "target" in step:
        state = playlist_state(initial)
        if state["videos"] == step["target"]:
            step["phase"] = "remote_complete"
            save()
            return
        observed = step.get("observed")
        if observed is None and state == step.get("before"):
            observed = state  # a crash before any observable write can resume from that baseline
        if observed is None:
            raise ValueError("Recovery's last remote state is uncertain. The playlist was preserved. "
                             "Review it in YouTube Music before retrying Undo.")
        target = keeper_target({"prev": step["target"], "post": observed["videos"],
                                "post_state": observed}, state)
    step["target"] = list(target)
    step["before"] = playlist_state(initial)
    step["phase"] = "restoring"
    step["observed"] = None
    save()
    result = restore_playlist_sequence(client, playlist_id, target)
    detail = existing_playlist(client, playlist_id)
    if detail is not None:
        step["observed"] = playlist_state(detail)
    if (result.complete and step["observed"] is not None
            and step["observed"]["videos"] == list(target)):
        step["phase"] = "remote_complete"
        save()
        return
    save()
    raise ValueError(result.error or "The complete recovery could not be verified. Retry Undo to continue.")


def find_created(client, marker):
    listing = client.get_library_playlists(limit=None)
    if not isinstance(listing, list) or any(not isinstance(p, dict) or not p.get("playlistId") for p in listing):
        raise ValueError("Could not scan the complete playlist library for the pending recovery.")
    found = []
    for item in listing:
        try:
            detail = client.get_playlist(item["playlistId"], limit=None)
        except Exception:
            logger.debug('Skipping unreadable playlist %s while scanning for undo marker',
                         item.get("playlistId"), exc_info=True)
            continue
        if isinstance(detail, dict) and marker in (detail.get("description") or ""):
            found.append(item["playlistId"])
    if len(set(found)) == 1:
        return found[0]
    raise ValueError(f"The playlist creation response was lost. Retry Undo to locate recovery marker "
                     f"'{marker}'. A second playlist will not be created automatically.")


def recover_destination(client, payload, description, step, save, now):
    if not step.get("created_id"):
        original = existing_playlist(client, payload["ytm_playlist_id"])
        if original is not None:
            # A failed/lost forward deletion can leave the source alive. Preserve any later
            # edits and use that original rather than creating a duplicate restoration.
            step["created_id"] = payload["ytm_playlist_id"]
            step["phase"] = "remote_complete"
            step["original_survived"] = True
            save()
        elif step["phase"] == "creating":
            step["created_id"] = find_created(client, step["marker"])
            step["created_at"] = now
            step['phase'] = 'created'
            save()
        else:
            step["phase"] = "creating"
            save()
            try:
                new_id = client.create_playlist(payload["title"], description + '\n' + step["marker"])
            except Exception as exc:
                if http_status(exc) in (400, 401, 403):
                    step["phase"] = "pending"
                    save()
                    raise ValueError("YouTube rejected playlist creation. Reconnect and retry Undo.") from exc
                new_id = find_created(client, step["marker"])
            if not isinstance(new_id, str) or not new_id:
                raise ValueError("YouTube did not return the recovery playlist ID. Retry Undo to locate it.")
            step["created_id"] = new_id
            step["created_at"] = now
            step["phase"] = "created"
            save()  # commit the ID before any track writes or local materialization
    return step["created_id"]


def delete_recovered_copy(client, step, save):
    step["phase"] = "deleting"
    save()
    error = None
    try:
        result = client.delete_playlist(step["ytm"])
    except Exception as exc:
        error, result = exc, None
    status = mutation_status(result)
    if status is not None and status != "STATUS_SUCCEEDED":
        step['phase'] = 'failed'
        save()
        raise ValueError("YouTube has not confirmed deletion of the copied playlist: "
                         "it rejected the request. Retry Undo to recheck it.")
    if existing_playlist(client, step["ytm"]) is not None:
        raise ValueError(f"YouTube has not confirmed deletion of copy {step['ytm']}. "
                         "It was preserved. Retry Undo to check again.") from error
