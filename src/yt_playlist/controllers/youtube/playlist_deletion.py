"""Durable forward deletion intent, shared by manual deletion, merges and collection.

Every remote write has a committed backup reference first. Interrupted writes are
read back on recovery; recovery never replays a destructive request.
"""
import json
import logging
from contextlib import ExitStack
from types import SimpleNamespace

from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.integrations.youtube_music_errors import PlaylistBrowseShell
from yt_playlist.controllers.youtube.playlist_snapshot import (
    PlaylistAbsenceUncertain, absence_after_missing_detail, http_status,
    playlist_if_present, playlist_in_library)
from yt_playlist.library.playlist_backups import backup_playlist
from yt_playlist.controllers.youtube.playlist_mutation import mutation_status
from yt_playlist.util.action_kinds import APPLY_MERGE, DELETE_PLAYLIST, GC_GENERATED, MOVE_IDENTITY, PLAN
from yt_playlist.util.retry import with_retry

logger = logging.getLogger(__name__)


class _PlaylistStillPresent(ValueError):
    """The provider still returns a complete playlist after deletion."""


def _deletion_confirmed(client, playlist_id):
    try:
        detail = playlist_if_present(client, playlist_id)
    except PlaylistBrowseShell:
        # Only use this signal to reconcile a saved attempt. The same account's
        # complete library must independently confirm that the target is gone.
        if not playlist_in_library(client, playlist_id, certified=True):
            return True
        raise
    if detail is not None:
        return False
    absent, _ = absence_after_missing_detail(client, playlist_id)
    if not absent:
        raise PlaylistAbsenceUncertain('YouTube playlist detail and listing disagree')
    return True


def _confirm_after_write(client, playlist_id):
    def read():
        if not _deletion_confirmed(client, playlist_id):
            raise _PlaylistStillPresent('YouTube still returns the playlist after deletion')

    with_retry(read, operation='playlist deletion readback')


def deletion_status(undo):
    phases = {entry["phase"] for entry in undo.get("deletions", [])}
    if phases - {"complete", "failed", "cancelled"}:
        return "delete_pending"
    return "delete_failed" if "failed" in phases else "executed"


@finalizer
def cancel_prepared_deletions(store, action_id, now):
    """Cancel queued remote deletions that have not yet been sent to YouTube."""
    action = store.actions.get_action(action_id)
    if action is None or action.status != 'delete_pending':
        return action
    undo = json.loads(action.undo_json or '{}')
    entries = undo.get('deletions', [])
    changed = False
    for entry in entries:
        if entry.get('phase') == 'prepared':
            entry['phase'] = 'cancelled'
            changed = True
    if not changed:
        return action
    store.actions.update_action(action_id, deletion_status(undo), now, json.dumps(undo))
    return store.actions.get_action(action_id)


def delete_saved_playlist(store, playlist_id, now):
    """Back up and remove an unmirrored playlist with the ordinary Undo action."""
    state = store.youtube.mirror_state(playlist_id)
    if state is None:
        return
    if state['provider_playlist_id'] is not None or state['mirror_attempt']:
        raise ValueError('Playlist mirror must be reconciled before deletion')
    backup = backup_playlist(store, playlist_id, now, None)

    @finalizer
    def publish():
        with store.youtube.hold_mirror(playlist_id), atomic_write(store):
            if store.youtube.mirror_state(playlist_id) != state:
                raise ValueError('Playlist changed during backup')
            store.playlists.remove_playlist(playlist_id)
            store.actions.record_action(DELETE_PLAYLIST,
                json.dumps({'playlist_id': playlist_id, 'title': state['title']}), '{}',
                'executed', json.dumps({'backup': backup}), now)

    publish()


@finalizer
def queue_playlist_delete(store, playlist_id, now):
    """Save intent and hide a playlist locally before any provider request."""
    playlist = store.playlists.get_playlist(playlist_id)
    if playlist is None:
        return None
    previous = pending_deletion(store, playlist)
    if previous is not None:
        return previous.id
    entry = {"identity": playlist.account_id, "ytm": playlist.provider_playlist_id,
             "title": playlist.title, "backup": None, "phase": "prepared"}
    action_id = store.actions.record_action(DELETE_PLAYLIST,
        json.dumps({"playlist_id": playlist_id, "ytm": playlist.provider_playlist_id,
                    "title": playlist.title}), "{}", "delete_pending",
        json.dumps({"deletions": [entry]}), now)
    store.playlists.hide_playlist(playlist.playlist_scope_id)
    return action_id


@finalizer
def queue_retry_playlist_delete(store, action_id, now):
    """A retry gets its own backup and journal; the original remains in history."""
    action = store.actions.get_action(action_id)
    if action is None or action.kind != DELETE_PLAYLIST or action.status != 'delete_failed':
        raise ValueError('Deletion retry unavailable')
    entries = json.loads(action.undo_json).get('deletions', [])
    if len(entries) != 1 or entries[0].get('confirmed_present') is not True:
        raise ValueError('Deletion retry unavailable')
    params = json.loads(action.params_json)
    if params.get('retry_action_id'):
        raise ValueError('Deletion was already retried')
    playlist_id = params['playlist_id']
    queued = queue_playlist_delete(store, playlist_id, now)
    if queued is None or queued == action_id:
        raise ValueError('Playlist is no longer available for deletion')
    params['retry_action_id'] = queued
    store.actions.update_action(action_id, 'delete_failed', now, params_json=json.dumps(params))
    return queued


def _queued_entries(action):
    if action is None or action.kind not in (DELETE_PLAYLIST, APPLY_MERGE) or action.status != 'delete_pending':
        return []
    entries = json.loads(action.undo_json).get('deletions', [])
    if action.kind == DELETE_PLAYLIST:
        return entries if len(entries) == 1 and entries[0].get('phase') == 'prepared' else []
    return [entry for entry in entries if entry.get('phase') == 'prepared']


def queued_playlist_deletions(store):
    return [action.id for action in store.actions.playlist_deletions('delete_pending', include_merges=True)
            if _queued_entries(action)]


def unconfirmed_playlist_deletions(store):
    pending = []
    for action in store.actions.playlist_deletions('delete_pending', include_merges=True):
        try:
            entries = json.loads(action.undo_json).get('deletions', [])
        except (ValueError, TypeError, AttributeError):
            continue
        if entries and any(entry.get('phase') not in ('prepared', 'complete', 'cancelled') for entry in entries):
            pending.append(action.id)
    return pending


def _reconcile_failed_run(store, action_id, clients, now):
    try:
        action = store.actions.get_action(action_id)
        if action is not None and action.status in ('delete_pending', 'delete_failed'):
            undo = json.loads(action.undo_json)
            entries = undo.get('deletions', [])
            if any(entry.get('phase') not in ('prepared', 'complete', 'cancelled') for entry in entries):
                reconcile_deletion(store, action_id, clients, now)
                return
            changed = False
            for entry in entries:
                if entry.get('phase') != 'prepared':
                    continue
                client = clients.get(entry['identity'])
                if client is None:
                    continue
                confirmed = _deletion_confirmed(client, entry['ytm'])
                current = store.actions.get_action(action_id)
                if current is None or current.revision != action.revision:
                    return
                if confirmed:
                    entry['phase'] = 'remote_complete'
                    _save(store, action_id, undo, now)
                    _prune(store, action, entry)
                    entry['phase'] = 'complete'
                else:
                    entry['phase'] = 'failed'
                    entry['error'] = 'The playlist is still on YouTube.'
                    entry['confirmed_present'] = True
                changed = True
            if changed:
                _save(store, action_id, undo, now)
    except Exception:
        # An unavailable read keeps the saved intent pending. Only a complete
        # read that confirms the playlist still exists can create a retry card.
        logger.warning('Failed to reconcile failed playlist deletion action=%s', action_id, exc_info=True)


def run_playlist_delete(store, action_id, clients, now):
    """Complete one queued deletion or merge background deletion from its durable action."""
    action = store.actions.get_action(action_id)
    entries = _queued_entries(action)
    if not entries:
        return
    if action.kind == APPLY_MERGE:
        for entry in entries:
            client = clients.get(entry['identity'])
            if client is None:
                continue
            target = SimpleNamespace(
                id=entry.get('playlist_id'),
                account_id=entry['identity'],
                provider_playlist_id=entry['ytm'],
                title=entry.get('title') or entry['ytm'],
            )
            try:
                delete_backed_up(store, target, client, entry['backup'], now,
                                 kind=APPLY_MERGE, action_id=action_id)
            except Exception:
                _reconcile_failed_run(store, action_id, clients, now)
                raise
        return
    entry = entries[0]
    client = clients.get(entry['identity'])
    if client is None:
        return
    playlist_id = json.loads(action.params_json)['playlist_id']
    playlist = store.playlists.get_playlist(playlist_id)
    if playlist is None:
        return
    store.playlists.hide_playlist(playlist.playlist_scope_id)
    try:
        backup = backup_playlist(store, playlist_id, now, client)
        current = store.actions.get_action(action_id)
        if current is None or current.revision != action.revision or current.status != 'delete_pending':
            return
        delete_backed_up(store, playlist, client, backup, now, kind=DELETE_PLAYLIST,
                         action_id=action_id)
    except Exception:
        _reconcile_failed_run(store, action_id, clients, now)
        raise


def _save(store, action_id, undo, now,claims=None):
    store.actions.save_deletion_progress(action_id,undo,now,claims or {})


@finalizer
def _prune(store, action, entry):
    # Confirmed remote absence applies to every saved membership of that object.
    # Resolve system lists through their account so their scopes stay separate.
    with store._lock:
        scope = store.playlists.playlist_reference(entry["ytm"], entry["identity"])
        for playlist in store.playlists.get_playlists():
            if playlist.playlist_scope_id == scope:
                store.playlists.remove_playlist(playlist.id)
    if action.kind == GC_GENERATED:
        store.playlist_recipes.delete_cluster_canvas(entry["ytm"])


def pending_deletion(store, playlist):
    """Find an interrupted attempt before a repeated UI request or GC can start a new one."""
    return store.actions.get_pending_deletion(playlist.account_id, playlist.provider_playlist_id)


@finalizer
def _begin_reconciliation(store, action_id, now):
    action = store.actions.get_action(action_id)
    if action is None or action.status not in ("delete_pending", "delete_failed"):
        raise ValueError("This action has no pending deletion. Reload the Action Log.")
    undo = json.loads(action.undo_json)
    tokens = {}
    try:
        for entry in undo.get('deletions', []):
            target = entry['identity'], entry['ytm']
            if entry['phase'] not in ('prepared', 'complete', 'cancelled') and target not in tokens:
                tokens[target] = store.actions.begin_deletion(action_id, *target, now, reconcile=True)
    except BaseException:
        for token in tokens.values():
            store.actions.release_deletion(token)
        raise
    return action, undo, tokens


def reconcile_deletion(store, action_id, clients, now):
    """Resolve a pending attempt using complete reads, without another deletion."""
    with ExitStack() as claims:
        action, undo, tokens = _begin_reconciliation(store, action_id, now)
        for token in tokens.values():
            claims.callback(store.actions.release_deletion, token)
        for entry in undo.get("deletions", []):
            if entry["phase"] in ("complete", "cancelled"):
                continue
            if entry["phase"] == "prepared":
                continue
            if entry["phase"] == "remote_complete":
                # Absence was already verified and committed before local cleanup.
                # An unavailable reconnect must not strand that local completion.
                _prune(store, action, entry)
                entry["phase"] = "complete"
                _save(store, action_id, undo, now,tokens)
                continue
            client = clients.get(entry["identity"])
            if client is None:
                raise ValueError("Reconnect the playlist's account and recheck its deletion.")
            try:
                confirmed = _deletion_confirmed(client, entry["ytm"])
            except Exception as exc:
                entry["phase"] = "uncertain"
                _save(store, action_id, undo, now,tokens)
                raise ValueError("Deletion is still unconfirmed. The backup is saved; reconnect "
                                 "and recheck in the Action Log. No deletion was retried.") from exc
            if not confirmed:
                entry["phase"] = "failed"
                entry["error"] = "The playlist still exists on YouTube. No deletion was retried."
                entry["confirmed_present"] = True
            else:
                entry["phase"] = "remote_complete"
                entry.pop("error", None)
                entry.pop("confirmed_present", None)
                _save(store, action_id, undo, now,tokens)
                _prune(store, action, entry)
                entry["phase"] = "complete"
            _save(store, action_id, undo, now,tokens)
        params = json.loads(action.params_json)
        if action.kind == MOVE_IDENTITY:
            params["deleted"] = all(entry["phase"] == "complete" for entry in undo["deletions"])
            if params["deleted"]:
                params["delete_error"] = None
        elif action.kind == APPLY_MERGE:
            params["deleted"] = list(dict.fromkeys([
                *params.get("deleted", []),
                *(entry.get("title", entry["ytm"]) for entry in undo["deletions"]
                  if entry["phase"] == "complete")]))
        store.actions.update_action(action_id, deletion_status(undo), now, params_json=json.dumps(params))
        return store.actions.get_action(action_id)


def resume_pending_deletion(store, playlist, client, now, *, recheck_failed=False):
    action = pending_deletion(store, playlist)
    if action is None and recheck_failed:
        failed = store.actions.get_failed_deletion(playlist.account_id, playlist.provider_playlist_id)
        if failed is not None and failed.kind == DELETE_PLAYLIST:
            action = failed
    if action is None:
        return None
    previously_failed = action.status == "delete_failed"
    action = reconcile_deletion(store, action.id, {playlist.account_id: client}, now)
    if previously_failed and action.status == "delete_failed":
        # This new, explicit request may proceed after a complete read of the
        # surviving playlist. It will take a fresh backup before another write.
        return None
    if action.status != "executed":
        raise ValueError("The previous deletion did not complete. The playlist was preserved. "
                         "Review the saved action before requesting deletion again.")
    undo = json.loads(action.undo_json)
    return next(entry["backup"] for entry in undo["deletions"]
                if entry["identity"] == playlist.account_id and entry["ytm"] == playlist.provider_playlist_id)


def resume_gc_deletion(store, playlist, clients, now):
    """Reconcile saved GC failures before considering a fresh, backed-up attempt.

    Reconciliation itself never writes to YouTube. A confirmed surviving GC target
    may proceed through the normal fresh-backup gate; other actions keep ownership
    of their failed deletion and require an explicit request.
    """
    target = (playlist.account_id, playlist.provider_playlist_id)
    action = (pending_deletion(store, playlist)
              or store.actions.get_failed_deletion(*target))
    if action is None:
        return None
    action = reconcile_deletion(store, action.id, clients, now)
    entries = json.loads(action.undo_json)["deletions"]
    entry = next(e for e in entries if (e["identity"], e["ytm"]) == target)
    if entry["phase"] == "complete":
        return entry["backup"]
    if action.kind != GC_GENERATED or len(entries) != 1:
        raise ValueError("A previous deletion still owns this playlist. Recheck its saved "
                         "action before explicitly requesting deletion again.")
    # A failed entry here means a complete read confirmed that the playlist exists.
    # The caller must take a new complete backup before recording another intent.
    return None


@finalizer
def _begin_backed_up_deletion(store, playlist, backup, now, *, kind, action_id, params):
    """Check and save one unsent attempt on the sole writer before transport."""
    new_action = action_id is None
    entry = {"identity": playlist.account_id, "ytm": playlist.provider_playlist_id,
             "title": playlist.title, "backup": backup, "phase": "pending"}
    if new_action:
        if pending_deletion(store, playlist) is not None:
            raise ValueError('A saved deletion already owns this playlist')
        action_id = store.actions.record_action(
            kind, json.dumps(params or {"ytm": playlist.provider_playlist_id, "title": playlist.title}),
            "{}", "delete_pending", json.dumps({"backup": backup, "deletions": [entry]}), now)
    action = store.actions.get_action(action_id)
    if action is None or (action.status not in ("planned", "executed", "delete_pending") and not (
            action.kind == APPLY_MERGE and action.status == 'delete_failed')):
        raise ValueError("This action changed before deletion. Reload the Action Log.")
    undo = json.loads(action.undo_json)
    entries = undo.setdefault("deletions", [])
    if new_action:
        entry = entries[0]
        if entry["phase"] != "pending":
            raise ValueError("This deletion was already reconciled. Reload the Action Log.")
    elif any(item["identity"] == playlist.account_id and item["ytm"] == playlist.provider_playlist_id
             for item in entries):
        entry = next(item for item in entries if item["identity"] == playlist.account_id
                     and item["ytm"] == playlist.provider_playlist_id)
        merge_retry = (action.kind == APPLY_MERGE and entry['phase'] == 'failed'
                       and entry.get('confirmed_present') is True)
        if not merge_retry and entry["phase"] != "prepared":
            raise ValueError("This deletion already has a saved attempt. Recheck it in the Action Log.")
        entry.update(backup=backup, phase="pending")
        entry.pop("error", None)
        entry.pop("confirmed_present", None)
    else:
        entries.append(entry)
    if action.kind in (PLAN, MOVE_IDENTITY):
        undo["backup"] = backup
    if backup != undo.get("backup") and backup not in undo.setdefault("backups", []):
        undo["backups"].append(backup)
    _save(store, action_id, undo, now)  # must commit before transport, including planned actions
    token = store.actions.begin_deletion(action_id, playlist.account_id, playlist.provider_playlist_id, now)
    return action_id, action, undo, entry, token


def delete_backed_up(store, playlist, client, backup, now, *, kind, action_id=None, params=None):
    """Attach durable intent to its owning action, then issue exactly one remote write."""
    action_id, action, undo, entry, token = _begin_backed_up_deletion(
        store, playlist, backup, now, kind=kind, action_id=action_id, params=params)
    with ExitStack() as claims:
        tokens = {(playlist.account_id,playlist.provider_playlist_id):token} if token is not None else {}
        claims.callback(store.actions.release_deletion,token)
        try:
            result = client.delete_playlist(playlist.provider_playlist_id)
        except Exception as exc:
            entry["phase"] = "failed" if http_status(exc) in (400, 401, 403) else "uncertain"
            entry["error"] = "Deletion was not confirmed. The backup is saved; recheck this action."
            _save(store, action_id, undo, now,tokens)
            raise
        status = mutation_status(result)
        if status is not None and status != "STATUS_SUCCEEDED":
            entry["phase"] = "failed"
            _save(store, action_id, undo, now,tokens)
            raise ValueError("YouTube rejected playlist deletion. The playlist and backup were retained.")
        try:
            _confirm_after_write(client, playlist.provider_playlist_id)
        except _PlaylistStillPresent as exc:
            entry["phase"] = "failed"
            _save(store, action_id, undo, now,tokens)
            raise ValueError("YouTube has not confirmed deletion. The playlist and backup were retained.") from exc
        except Exception as exc:
            entry["phase"] = "uncertain"
            _save(store, action_id, undo, now,tokens)
            raise ValueError("Deletion was not confirmed. Recheck the saved action before retrying.") from exc
        entry["phase"] = "remote_complete"
        _save(store, action_id, undo, now,tokens)  # retain remote completion even if local pruning fails
        _prune(store, action, entry)
        entry["phase"] = "complete"
        _save(store, action_id, undo, now,tokens)
    return action_id
