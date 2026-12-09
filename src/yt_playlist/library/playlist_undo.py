"""Claimed, journaled playlist recovery with verified remote outcomes."""
import json
import logging
from contextlib import ExitStack
from collections import Counter
from uuid import uuid4

from yt_playlist.core.playlist_backup_files import PlaylistBackupFiles
from yt_playlist.core import paths
from yt_playlist.core.worker_coordinator import finalizer

from yt_playlist.composition.sync_composition import synchronization
from yt_playlist.library.playlist_mutation import mutation_status, restore_playlist_sequence
from yt_playlist.library.playlist_positions import cancel_insertions
from yt_playlist.library.playlist_snapshot import (
    http_status as _http_status, playlist_if_present)
from yt_playlist.library.undo_conflicts import UndoConflict, keeper_target, playlist_state, require_unchanged_copy

logger = logging.getLogger(__name__)


def _existing(client, playlist_id):
    """Only an explicit remote 404 establishes absence; connection/parser failures do not."""
    try:
        return playlist_if_present(client, playlist_id)
    except Exception as exc:
        raise ValueError(f"Could not establish whether playlist {playlist_id} exists. "
                         "Reconnect YouTube Music and retry Undo.") from exc


def _client(clients, identity):
    if identity not in clients:
        raise ValueError(f"Account {identity} is unavailable. Reconnect it and retry Undo.")
    return clients[identity]


def _refresh(store, client, identity, playlist_id, title, now, *, created_at=None, merge_local=False,
             expected_videos=None):
    expected_revision = store.playlists.playlist_revision(identity, playlist_id)
    detail = _existing(client, playlist_id)
    if detail is None:
        raise ValueError(f"Recovered playlist {playlist_id} is missing. Review it before retrying Undo.")
    title = detail.get("title") or title or "Restored"
    if expected_videos is not None and playlist_state(detail)['videos'] != expected_videos:
        raise ValueError('The recovered playlist changed before its local copy was updated')
    synchronization(store).refresh(identity, client, playlist_id, title, now, snapshot=detail,
                     expected_revision=expected_revision, created_at=created_at)
    if merge_local:
        playlist = store.playlists.get_playlist_for_account(identity, playlist_id)
        # Ordinary account sync deliberately leaves local playlists alone.
        # Recovery must also import its verified remote inverse, using the same
        # conflict checks as the mirror worker and without sending another write.
        if playlist is not None:
            outcome = store.playlists.reconcile_mirror(
                playlist.id, {identity: client}, observe_only=True)
            if outcome == 'pending_handles':
                state = store.playlists.mirror_state(playlist.id)
                baseline = json.loads(state['mirror_baseline']) if state['mirror_baseline'] else None
                projected = store.playlists._mirror_projection(state)
                if (baseline and baseline['local_revision'] == state['local_revision']
                        and [(item['local_id'], item['video_id']) for item in baseline['items']]
                        == [(item['local_id'], item['video_id']) for item in projected]):
                    # Undo has verified its remote inverse. Stable occurrence
                    # handles are unnecessary to publish that exact read when
                    # the local copy still matches the forward baseline.
                    store.playlists.accept_confirmed_remote_edit(playlist.id, detail)
                    outcome = 'imported'
            if outcome not in ('confirmed', 'imported'):
                raise ValueError('The saved playlist has changed. Its local edits were preserved; '
                                 'review this Undo before continuing.')


def recovery_steps(undo, markers):
    steps = []
    cancelled_backups = {entry.get("backup") for entry in undo.get("deletions", [])
                         if entry.get("phase") == "cancelled" and entry.get("backup")}
    backups = list(undo.get("backups", []))
    if undo.get("backup"):
        backups.append(undo["backup"])
    # Restore deleted sources before removing transferred songs from keepers or a move destination.
    for index, backup in enumerate(dict.fromkeys(backups)):
        step = {"kind": "backup", "backup": backup, "phase": "pending",
                "marker": markers[index]}
        if backup in cancelled_backups:
            step["deletion_cancelled"] = True
        steps.append(step)
    steps.extend({"kind": "keeper", "entry": entry, "phase": "pending"}
                 for entry in undo.get("restored", []))
    if undo.get("new_ytm") is not None:
        steps.append({"kind": "copy", "ytm": undo["new_ytm"],
                      "identity": undo.get("target_identity"), "post": undo.get("post"),
                      "phase": "pending"})
    if undo.get('local_copy') is not None:
        steps.append({'kind': 'local_copy', **undo['local_copy'], 'phase': 'pending'})
    return steps


def _steps(undo, action_id):
    backups = list(undo.get('backups', [])) + ([undo['backup']] if undo.get('backup') else [])
    markers = [f'TuneConsole undo {action_id}/{index}/{uuid4().hex}'
               for index in range(len(dict.fromkeys(backups)))]
    return recovery_steps(undo, markers)


def _verify_restored_sources(store, clients, steps, files):
    """Recheck durable completed steps before taking away another remote copy on a retry."""
    for step in steps:
        if step["kind"] != "backup":
            continue
        payload = files.load(step['backup'])
        if payload.get('ytm_playlist_id') is None or step.get('restored_local_only'):
            if store.playlists.get_playlist(step.get('created_id')) is None:
                raise ValueError("A restored source is missing. The remaining playlists were preserved.")
            continue
        client = _client(clients, payload.get("identity_id"))
        detail = _existing(client, step["created_id"])
        required = Counter(t["video_id"] for t in payload.get("tracks", []))
        actual = Counter(t["videoId"] for t in detail["tracks"]) if detail is not None else Counter()
        if detail is None or required - actual:
            raise ValueError("A restored source is missing or has changed. The remaining playlists "
                             "were preserved. Review the source in YouTube Music before retrying Undo.")


def _restore(client, playlist_id, target, step, save):
    """Persist the target before writes, and retain a verified partial state for a safe retry."""
    initial = _existing(client, playlist_id)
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
    detail = _existing(client, playlist_id)
    if detail is not None:
        step["observed"] = playlist_state(detail)
    if (result.complete and step["observed"] is not None
            and step["observed"]["videos"] == list(target)):
        step["phase"] = "remote_complete"
        save()
        return
    save()
    raise ValueError(result.error or "The complete recovery could not be verified. Retry Undo to continue.")


def _find_created(client, marker):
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


def _restore_backup(store, clients, step, now, save, files):
    payload = files.load(step['backup'])
    if payload.get('snapshot_version') == 3 and payload.get('ytm_playlist_id') is None:
        _restore_saved_backup(store, payload, step, now, save)
        return
    if (payload.get('snapshot_version') == 3 and step.get('deletion_cancelled')
            and payload.get('identity_id') not in clients):
        step['restored_local_only'] = True
        _restore_saved_backup(store, payload, step, now, save)
        return
    if payload.get('snapshot_version', 1) not in (1, 2, 3):
        raise ValueError('Unsupported playlist backup version. Review it before recovering manually.')
    identity = payload.get("identity_id")
    client = _client(clients, identity)
    from yt_playlist.library.playlist_metadata import GENERATED_DESCRIPTION, PROMOTED_DESCRIPTION, is_generated_description
    provenance = payload.get('provenance') or store.playlists.playlist_provenance(payload['ytm_playlist_id'])
    description = payload.get('description') or provenance.get('description') or 'Recreated by TuneConsole undo'
    if is_generated_description(description) and provenance['origin'] == 'ordinary':
        provenance = {'origin': 'tuneconsole', 'adopted': False, 'description': description}
    if provenance['origin'] == 'tuneconsole':
        marker = PROMOTED_DESCRIPTION if provenance['adopted'] else GENERATED_DESCRIPTION
        if provenance['adopted'] and is_generated_description(description):
            description = PROMOTED_DESCRIPTION
        elif marker.casefold() not in description.casefold():
            description += '\n' + marker
    target = [t.get("video_id") for t in payload.get("tracks", [])]
    if any(not isinstance(v, str) or not v for v in target):
        raise ValueError("The backup contains unidentified items. Review it before recovering manually.")
    if not step.get("created_id"):
        original = _existing(client, payload["ytm_playlist_id"])
        if original is not None:
            # A failed/lost forward deletion can leave the source alive. Preserve any later
            # edits and use that original rather than creating a duplicate restoration.
            step["created_id"] = payload["ytm_playlist_id"]
            step["phase"] = "remote_complete"
            step["original_survived"] = True
            save()
        elif step["phase"] == "creating":
            step["created_id"] = _find_created(client, step["marker"])
            step["created_at"] = now
            step['phase'] = 'created'
            save()
        else:
            step["phase"] = "creating"
            save()
            try:
                new_id = client.create_playlist(payload["title"], description + '\n' + step["marker"])
            except Exception as exc:
                if _http_status(exc) in (400, 401, 403):
                    step["phase"] = "pending"
                    save()
                    raise ValueError("YouTube rejected playlist creation. Reconnect and retry Undo.") from exc
                new_id = _find_created(client, step["marker"])
            if not isinstance(new_id, str) or not new_id:
                raise ValueError("YouTube did not return the recovery playlist ID. Retry Undo to locate it.")
            step["created_id"] = new_id
            step["created_at"] = now
            step["phase"] = "created"
            save()  # commit the ID before any track writes or local materialization
    new_id = step["created_id"]
    if not step.get('original_survived'):
        store.playlists.set_playlist_provenance(new_id, origin=provenance['origin'],
                                               adopted=provenance['adopted'], description=description)
        group = payload.get('group', store.playlists.get_playlist_groups().get(payload['ytm_playlist_id']))
        if group:
            store.playlists.set_playlist_group(new_id, group)
    if step["phase"] != "remote_complete":
        _restore(client, new_id, target, step, save)
    if payload.get('local_playlist') is not None:
        detail = _existing(client, new_id)
        if detail is None:
            raise ValueError('The recovery mirror is unavailable')
        _restore_saved_backup(store, payload, step, now, save, remote=new_id, detail=detail)
    else:
        _refresh(store, client, identity, new_id, payload.get("title"), now,
                 created_at=step.get("created_at"))


def _restore_saved_backup(store, payload, step, now, save, *, remote=None, detail=None):
    """Recreate the authoritative occurrences without requiring a provider account."""
    from yt_playlist.core.db_writes import atomic_write

    saved = payload['local_playlist']
    entries = [(item['track_source_id'], item['recording_id'], item['recording_reference'],
                item['playback_source_policy'], item['source_pin_id']) for item in saved['entries']]
    positions = []
    if remote is not None:
        entries, positions = store.playlists.prepare_saved_playlist_restore(
            saved, payload['local_projection'], detail)

    @finalizer
    def publish():
        with atomic_write(store):
            original = store.playlists.get_playlist(payload['playlist_id'])
            if original is not None:
                restored = original.id
            elif (previous := step.get('local_created_id' if remote else 'created_id')) and (
                    store.playlists.get_playlist(previous) is not None):
                restored = previous
            else:
                provenance = payload.get('provenance') or {}
                if remote is not None:
                    restored = store.playlists.publish_saved_playlist_restore(saved, entries, positions,
                        account_id=payload['identity_id'], remote=remote, now=now)
                else:
                    restored = store.playlists.create_device_playlist(saved['title'], entries,
                        generated=bool(saved['device_generated']), account_id=payload.get('identity_id'), now=now,
                        allow_empty=True)
                scope = store.playlists.get_playlist(restored).playlist_scope_id
                if payload.get('group'):
                    store.playlists.set_playlist_group(scope, payload['group'])
                if provenance:
                    store.playlists.set_playlist_provenance(scope, **provenance)
                if payload.get('recipe') is not None:
                    store.playlist_recipes.set_recipe(scope, payload['recipe'], now)
            step['local_created_id' if remote else 'created_id'] = restored
            step['phase'] = 'remote_complete'
            save()

    publish()


def _prepare_local_copy(store, step):
    state = store.playlists.mirror_state(step['playlist_id'])
    if state is None:
        return
    if state['local_revision'] != step['revision']:
        raise UndoConflict('copy_changed')
    if step.get('ytm') is not None:
        if (state['provider_playlist_id'] != step['ytm']
                or state['account_id'] != step['identity']):
            raise UndoConflict('copy_changed')
        return
    # A lost create/update response is not proof that there is no mirror.
    if state['mirror_attempt']:
        raise UndoConflict('copy_snapshot')
    if state['provider_playlist_id'] is not None:
        baseline = json.loads(state['mirror_baseline']) if state['mirror_baseline'] else {}
        post = baseline.get('initial_post')
        if post is None or post['revision'] != step['revision']:
            raise UndoConflict('copy_snapshot')
        step.update(identity=state['account_id'], ytm=state['provider_playlist_id'], post=post)


def _remove_local_copy(store, step):
    if store.playlists.device_playlist(step['playlist_id']) is None:
        return
    if not store.playlists.remove_playlist(step['playlist_id'], expected_local_revision=step['revision']):
        raise UndoConflict('copy_changed')


def _delete_copy(store, clients, step, save, now, files):
    client = _client(clients, step["identity"])
    detail = _existing(client, step["ytm"])
    if detail is not None:
        if step['phase']=='deleting':
            raise ValueError('The prior copy deletion outcome is unknown. The playlist still appears present; '
                             'it was preserved and no deletion was replayed. Recheck this same Undo later.')
        require_unchanged_copy(step.get("post"), playlist_state(detail))
        if not step.get('deletion_backup'):
            from yt_playlist.library.playlist_backups import backup_remote_playlist
            step['deletion_backup'] = backup_remote_playlist(
                store,step['identity'],step['ytm'],detail.get('title'),now,detail,files=files)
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
        if _existing(client, step["ytm"]) is not None:
            raise ValueError(f"YouTube has not confirmed deletion of copy {step['ytm']}. "
                             "It was preserved. Retry Undo to check again.") from error
    if step['kind'] == 'local_copy':
        _remove_local_copy(store, step)
        return
    for pl in store.playlists.get_playlists():
        if pl.account_id == step["identity"] and pl.provider_playlist_id == step["ytm"]:
            store.playlists.remove_playlist(pl.id)


def undo_action(store, action_id, clients, now, *, files=None):
    files = files or PlaylistBackupFiles(paths.backups_dir())
    with ExitStack() as claims:
        action = store.actions.get_action(action_id)
        if action is not None and action.status == "delete_pending":
            from yt_playlist.library.playlist_deletion import cancel_prepared_deletions
            action = cancel_prepared_deletions(store, action_id, now)
        if action is not None and action.status in ("delete_pending", "delete_failed"):
            from yt_playlist.library.playlist_deletion import reconcile_deletion
            reconcile_deletion(store, action_id, clients, now)
        action = store.actions.claim_undo(action_id, now)
        undo = json.loads(action.undo_json or "{}")
        recovery = undo.get("recovery")
        if recovery is None:
            recovery = undo["recovery"] = {"version": 2, "steps": _steps(undo, action_id)}
        target_claims = []

        def save():
            store.actions.save_undo_progress(action_id, undo, now,claim_token=action.execution_token,target_claims=target_claims)

        try:
            if recovery["version"] == 1:
                # Preserve every marker, created ID, conflict baseline and completed phase from
                # an older journal; only its execution order changes, before any remote write.
                recovery["steps"].sort(key=lambda step: step["kind"] != "backup")
                recovery["version"] = 2
            elif recovery["version"] != 2:
                raise ValueError("Unsupported recovery journal version. Review this action manually.")
            recovery.pop("error", None)
            recovery.pop("reason", None)
            for step in recovery['steps']:
                if step['kind'] == 'local_copy' and step['phase'] != 'complete':
                    claims.enter_context(store.playlists.hold_mirror(step['playlist_id']))
                    _prepare_local_copy(store, step)
            save()
            target_claims = store.actions.claim_undo_targets(action_id,action.execution_token,now)
            for target_claim in target_claims:
                claims.callback(store.actions.release_deletion,target_claim)
            if not recovery["steps"]:
                raise ValueError("This action has no recovery snapshot. Review it before recovering manually.")
            sources_verified = False
            for step in recovery["steps"]:
                if step["phase"] == "complete":
                    continue
                if step["kind"] in ("keeper", "copy", "local_copy") and not sources_verified:
                    _verify_restored_sources(store, clients, recovery["steps"], files)
                    sources_verified = True
                if step["kind"] == "keeper":
                    entry = step["entry"]
                    if entry.get("local"):
                        pl = (store.playlists.get_playlist(entry["playlist_id"])
                              if entry.get("playlist_id") is not None else None)
                        if pl is None and entry.get("ytm") is not None:
                            pl = next((p for p in store.playlists.get_playlists()
                                       if p.account_id == entry["identity"]
                                       and p.provider_playlist_id == entry["ytm"]), None)
                        if pl is None:
                            raise ValueError("The kept playlist is missing.")
                        state = store.playlists.mirror_state(pl.id)
                        if (entry.get("post_local_revision") is not None
                                and (state is None or state["local_revision"] != entry["post_local_revision"])):
                            raise ValueError("The saved playlist has changed. Its local edits were preserved; "
                                             "review this Undo before continuing.")
                        cancel_insertions(store, pl.id, now)
                        payload = files.load(entry["backup"])
                        saved = payload["local_playlist"]
                        restored_entries = [
                            (item["id"], item["track_source_id"], item["recording_id"],
                             item["recording_reference"], item["playback_source_policy"],
                             item["source_pin_id"])
                            for item in saved["entries"]
                        ]
                        store.playlists.replace_device_playlist(pl.id, restored_entries, now=now)
                    else:
                        client = _client(clients, entry["identity"])
                        target = step.get("target")
                        if step["phase"] != "remote_complete":
                            if target is None:
                                detail = _existing(client, entry["ytm"])
                                if detail is None:
                                    raise ValueError("The kept playlist is missing. Review it in YouTube Music.")
                                target = keeper_target(entry, playlist_state(detail))
                        pl = next((p for p in store.playlists.get_playlists() if p.account_id == entry["identity"]
                                   and p.provider_playlist_id == entry["ytm"]), None)
                        if pl is not None:
                            # Retire placement intent before recovery writes or its targeted
                            # refresh; a failed recovery must not resume the superseded move.
                            cancel_insertions(store, pl.id, now)
                        if step["phase"] != "remote_complete":
                            _restore(client, entry["ytm"], target, step, save)
                        _refresh(store, client, entry["identity"], entry["ytm"], pl.title if pl else None, now,
                                 merge_local=True, expected_videos=step['target'])
                elif step["kind"] == "backup":
                    _restore_backup(store, clients, step, now, save, files)
                elif step["kind"] == "copy":
                    _delete_copy(store, clients, step, save, now, files)
                elif step['kind'] == 'local_copy':
                    # Recheck after acquiring the remote claims. A local edit
                    # made while those claims were acquired must survive Undo.
                    _prepare_local_copy(store, step)
                    if step.get('ytm') is not None:
                        _delete_copy(store, clients, step, save, now, files)
                    else:
                        _remove_local_copy(store, step)
                else:
                    raise ValueError("Unsupported recovery step. Review this action before continuing.")
                step["phase"] = "complete"
                save()
            store.actions.finish_undo(action_id, undo, now,claim_token=action.execution_token,target_claims=target_claims)
        except Exception as exc:
            recovery["error"] = str(exc) or type(exc).__name__
            if isinstance(exc, UndoConflict):
                recovery['reason'] = exc.reason
            store.actions.save_undo_progress(action_id, undo, now, failed=True,claim_token=action.execution_token,target_claims=target_claims)
            complete = sum(s["phase"] == "complete" for s in recovery["steps"])
            raise ValueError(f"Undo incomplete ({complete}/{len(recovery['steps'])} steps complete). "
                             f"{recovery['error']} Progress is saved; retry this same Undo to continue.") from exc
