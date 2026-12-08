"""Planned merge/copy execution and edits of existing playlists."""
import json
import logging
from collections import Counter, deque
from contextlib import ExitStack
from dataclasses import dataclass, asdict
from types import SimpleNamespace
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.util.matching import fuzzy_ratio, normalize, track_artist
from yt_playlist.util.music_catalog import source_fields
from yt_playlist.util.retry import with_retry
from yt_playlist.library.playlist_backups import backup_playlist
from yt_playlist.library.playlist_catalog import fetch_song_duration
from yt_playlist.library.playlist_positions import cancel_insertions, retry_insertions
from yt_playlist.library.playlist_mutation import (
    apply_playlist_permutation, confirm_playlist_write, same_playlist_items)
from yt_playlist.library.playlist_snapshot import http_status, playlist_if_present, validate_playlist, read_playlist, saved_video
from yt_playlist.library.playlist_deletion import (
    delete_backed_up, deletion_status, pending_deletion, resume_pending_deletion, reconcile_deletion)
from yt_playlist.library.undo_capture import (
    capture_copy, capture_post as _capture_post, capture_post_snapshot as _capture_post_snapshot)
from yt_playlist.library.playlist_writes import (
    add_items as _add_items, add_items_resilient, account_additions, AdditionOutcome,
    PlaylistAddUncertain, retain_addition_snapshot, observe_snapshot_sources)
from yt_playlist.util.action_kinds import (
    PLAN, APPLY_MERGE, MOVE_IDENTITY, DELETE_EMPTY, DELETE_PLAYLIST,
    ADD_TRACKS, REMOVE_TRACK, RENAME_PLAYLIST, REMOVE_LOCAL_PLAYLIST)
from yt_playlist.library.cleanup_analysis import SYSTEM_PLAYLIST_IDS

logger = logging.getLogger(__name__)

class _MissingRequiredTracks(ActionInputError):
    """A verified contents conflict, separate from provider diagnostics."""
    def __init__(self, count):
        self.count = count
        super().__init__('merge_missing_required', count=count)

@dataclass
class Resolution:
    identity_key: str
    source_video_id: str | None
    target_video_id: str | None
    method: str  # reuse | search | unresolved

@dataclass
class MergePlan:
    source_playlist_id: int
    target_playlist_id: int
    additions: list[Resolution]
    unresolved: list[Resolution]

@dataclass
class PlannedExec:
    plan: MergePlan
    mode: str
    source_provider_playlist_id: str

def _require_distinct_playlists(source, target):
    if source.playlist_scope_id == target.playlist_scope_id:
        raise ActionInputError('playlist_same')

def serialize_plan(plan, mode, source_provider_playlist_id, source_title=None, target_title=None):
    params = {"source": plan.source_playlist_id, "target": plan.target_playlist_id,
              "mode": mode, "source_ytm": source_provider_playlist_id,
              "source_title": source_title, "target_title": target_title}
    payload = {"additions": [asdict(r) for r in plan.additions],
               "unresolved": [asdict(r) for r in plan.unresolved]}
    return json.dumps(params), json.dumps(payload)

def deserialize_plan(action) -> PlannedExec:
    params = json.loads(action.params_json)
    payload = json.loads(action.plan_json)
    plan = MergePlan(
        params["source"], params["target"],
        [Resolution(**d) for d in payload["additions"]],
        [Resolution(**d) for d in payload["unresolved"]])
    return PlannedExec(plan, params["mode"], params["source_ytm"])

def store_plan(store, plan, mode, source_provider_playlist_id, now) -> int:
    # capture titles now so the action log can name the playlists even after one is pruned
    src = store.playlists.get_playlist(plan.source_playlist_id)
    tgt = store.playlists.get_playlist(plan.target_playlist_id)
    if mode == "delete" and src is not None and tgt is not None:
        _require_distinct_playlists(src, tgt)
    params_json, plan_json = serialize_plan(
        plan, mode, source_provider_playlist_id,
        src.title if src else None, tgt.title if tgt else None)
    return store.actions.record_action(PLAN, params_json, plan_json, "planned", "{}", now)

def _tracks_with_meta(store, playlist_id):
    return store.playlists.get_playlist_tracks_with_meta(playlist_id)

def _resolve_in_target(target_client, key, title, artist, source_vid, source_dur, fuzzy_threshold):
    # Prefer reusing the source videoId; else fuzzy-search the target identity,
    # picking the best candidate (within +/-3s of source duration preferred, then highest score).
    if source_vid:
        return Resolution(key, source_vid, source_vid, "reuse")
    results = with_retry(lambda: target_client.search(f"{title} {artist}", "songs")) or []
    return resolve_search(key, title, artist, source_vid, source_dur, fuzzy_threshold, results)


def resolve_search(key, title, artist, source_vid, source_dur, fuzzy_threshold, results):
    """Choose a recording from detached search facts, preserving exact YouTube source identity."""
    want = normalize(f"{title} {artist}")
    best = None  # (within3s: bool, score: float, video_id)
    for r in results:
        score = fuzzy_ratio(want, normalize(f"{r.get('title','')} {track_artist(r)}"))
        if score < fuzzy_threshold:
            continue
        cand_dur = r.get("duration_seconds")
        within = source_dur is not None and cand_dur is not None and abs(cand_dur - source_dur) <= 3
        cand = (within, score, r.get("videoId"))
        if best is None or (cand[0], cand[1]) > (best[0], best[1]):
            best = cand
    # Only accept a search match we're confident is the SAME recording: either its duration matches
    # (within 3s) or the title/artist is near-exact. A merely-similar title (e.g. a 7-min extended mix
    # for the 3-min original) is left unresolved, so a move won't delete the source for a wrong substitute.
    if best is not None and (best[0] or best[1] >= 0.95):
        return Resolution(key, source_vid, best[2], "search")
    return Resolution(key, source_vid, None, "unresolved")

def _remote_snapshot(client, provider_playlist_id):
    return read_playlist(client, provider_playlist_id)


def _remote_keys(client, provider_playlist_id):
    """Exact remote video IDs, or None if the complete contents cannot be established."""
    try:
        detail = _remote_snapshot(client, provider_playlist_id)
    except Exception:  # noqa: BLE001 - deleted playlist or ytmusicapi parse failure
        logger.warning('Failed to read remote playlist %s', provider_playlist_id, exc_info=True)
        return None
    return {saved_video(t) for t in detail["tracks"]}

def _verify_and_delete(store, source_playlist_id, source_client, target_client, target_ytm, now,
                       *, retained_video_ids=(), excluded_video_ids=(), backups=None,
                       action_id) -> str:
    """Verify the kept copy and back up the source before its journaled deletion."""
    source = store.playlists.get_playlist(source_playlist_id)
    if source is None:
        raise ActionInputError('playlist_missing')
    # A second account's saved membership is still the same remote object.
    # Content verification cannot establish an independent surviving copy.
    if source.provider_playlist_id == target_ytm:
        raise ActionInputError('playlist_kept')
    if pending_deletion(store, source) is not None:
        raise ActionInputError('playlist_deletion_pending')
    # Only an explicit merge selection may exclude known sources. Fresh remote
    # additions must survive too; an acknowledgement cannot prove the kept copy.
    try:
        source_snapshot = _remote_snapshot(source_client, source.provider_playlist_id)
    except Exception as exc:
        raise ValueError("Couldn't read the source playlist from YouTube to verify its contents. "
                         "Refusing to delete. Re-sync and try again.") from exc
    source_keys = {saved_video(t) for t in source_snapshot["tracks"]}
    required = (source_keys - set(excluded_video_ids)) | set(retained_video_ids)
    target_keys = _remote_keys(target_client, target_ytm)
    if target_keys is None:
        raise ValueError("Couldn't read the kept playlist from YouTube to verify its contents. "
                         "Refusing to delete. Re-sync and try again.")
    missing = required - target_keys
    if missing:
        raise _MissingRequiredTracks(len(missing))
    backup_path = backup_playlist(store, source_playlist_id, now, source_client,
                                  snapshot=source_snapshot)
    if backups is not None:
        backups.append(backup_path)  # retain undo evidence even if the delete response is lost
    logger.warning("deleting source playlist %s (backup at %s)", source.provider_playlist_id, backup_path)
    delete_backed_up(store, source, source_client, backup_path, now, kind=PLAN,
                     action_id=action_id)
    return backup_path

def _reconcile(client, provider_playlist_id, desired_video_ids, *, snapshot=None):
    """Reconcile unique membership, retaining the write-constrained append order.

    Returns counts, the complete pre-write baseline, rejected IDs and the sequence
    constrained by those writes. A separate complete read must verify that sequence
    before it becomes Undo evidence.
    """
    detail = _remote_snapshot(client, provider_playlist_id) if snapshot is None else snapshot
    tracks = [{**t, 'videoId': saved_video(t)} for t in detail['tracks']]
    from yt_playlist.library.playlist_policy import unique_reconciliation
    to_add, to_remove, retained = unique_reconciliation(tracks, desired_video_ids)
    added, skipped = _add_items(client, provider_playlist_id, to_add, prior_tracks=tracks)
    if to_remove:
        client.remove_playlist_items(provider_playlist_id, to_remove)
    expected = retained + [v for v in to_add if v not in skipped]
    return added, len(to_remove), skipped, expected

def apply_result(store, clients, playlist_ids, result_video_ids, keep, now, *, reviewed_draft=None) -> dict:
    if reviewed_draft is None:
        return _apply_result(store, clients, playlist_ids, result_video_ids, keep, now)
    # The editor owns its saved attempt. Re-read before continuing an interrupted
    # write, including a lost deletion receipt; never create another action for it.
    for attempt in range(3):
        try:
            return _apply_result(store, clients, playlist_ids, result_video_ids, keep, now,
                                 reviewed_draft=reviewed_draft)
        except ActionInputError:
            raise
        except Exception:
            if attempt == 2 or store.actions.merge_attempt(reviewed_draft[0]) is None:
                raise
            logger.warning('resuming interrupted merge draft=%s attempt=%s/3',
                           reviewed_draft[0], attempt + 2)


def _apply_result(store, clients, playlist_ids, result_video_ids, keep, now, *, reviewed_draft=None) -> dict:
    """N-way track-level merge: set the kept playlist(s) to exactly result_video_ids.

    keep == "all": set every playlist in playlist_ids to the result (keep them all).
    keep == <playlist id>: set that one to the result and delete the others (each backed up first).
    """
    previous = store.actions.merge_attempt(reviewed_draft[0]) if reviewed_draft else None
    if previous and previous.status in ('undoing', 'undo_failed'):
        raise ValueError('Merge recovery is already being undone')
    if previous and previous.status in ('delete_pending', 'delete_failed'):
        previous = reconcile_deletion(store, previous.id, clients, now)
    saved_plan = json.loads(previous.plan_json) if previous else {}
    old_undo = json.loads(previous.undo_json) if previous else {}
    if saved_plan and saved_plan.get('draft_revision') == reviewed_draft[1]:
        result_video_ids, keep = saved_plan['videos'], saved_plan['keep']
    elif previous and saved_plan and not old_undo.get('deletions') and all(
            e.get('phase') == 'complete' for e in old_undo.get('restored', [])):
        # A changed editor selection is a new operation once the earlier writes
        # are completely known. Keep its Undo history as a separate action.
        previous, saved_plan, old_undo = None, {}, {}
    saved_members = {p['id']: SimpleNamespace(**p) for p in saved_plan.get('members', [])}
    pls = [store.playlists.get_playlist(pid) or saved_members.get(pid) for pid in playlist_ids]
    if any(p is None for p in pls):
        raise ActionInputError('playlist_missing')
    if len(pls) < 2:
        raise ActionInputError('merge_unavailable')
    by_scope = {}
    for playlist in pls:
        duplicate = by_scope.get(playlist.playlist_scope_id)
        if duplicate is not None:
            _require_distinct_playlists(duplicate, playlist)
        by_scope[playlist.playlist_scope_id] = playlist

    def client_for(pl):
        c = clients.get(pl.account_id)
        if c is None:
            raise ActionInputError('playlist_account_disconnected')
        return c

    keep_all = (str(keep) == "all")
    try:
        keep_id = None if keep_all else int(keep)
    except (ValueError, TypeError):
        raise ActionInputError('merge_keeper_required') from None
    keepers = pls if keep_all else [p for p in pls if p.id == keep_id]
    if not keepers:
        raise ActionInputError('merge_keeper_required')
    # YouTube auto-manages system playlists (Liked Music, Episodes for Later) and rejects every
    # added track. Merging *into* one would silently add nothing yet still delete the source. Refuse.
    sysk = next((p for p in keepers if p.provider_playlist_id in SYSTEM_PLAYLIST_IDS), None)
    if sysk is not None:
        raise ActionInputError('merge_system_keeper')
    droppers = [] if keep_all else [p for p in pls if p.id != int(keep)]
    result_video_ids = list(dict.fromkeys(v for v in result_video_ids if v))
    old_params = json.loads(previous.params_json) if previous else {}
    summary = {"added": old_params.get('added', 0), "removed": old_params.get('removed', 0),
               "skipped": 0, "deleted": old_params.get('deleted', []),
               "kept_ytm": keepers[0].provider_playlist_id, "kept_title": keepers[0].title}
    # Retain every keeper before mutation and record failures too. Undo evidence
    # stays unknown until an operation-constrained complete read verifies it.
    restored = old_undo.get('restored', [])
    for entry in restored:
        if entry['phase'] in ('pending', 'uncertain') and not any(
                p.account_id == entry['identity'] and p.provider_playlist_id == entry['ytm'] for p in keepers):
            _remote_snapshot(clients[entry['identity']], entry['ytm'])
            entry['phase'] = 'failed'  # read resolved; the changed selection no longer writes this keeper
    # Publish complete keeper backups before any membership or positional write.
    # These stay separate from deleted-source backups: Undo restores each keeper
    # through its conflict-aware keeper step rather than creating another playlist.
    aliases = {}
    keeper_snapshots = {}
    for pl in keepers:
        snapshot = _remote_snapshot(client_for(pl),pl.provider_playlist_id)
        keeper_snapshots[(pl.account_id, pl.provider_playlist_id)] = snapshot
        # A stable occurrence handle ties a cached source to Music's current
        # saved source. Do not add a second copy merely because that ID changed.
        state = store.playlists.mirror_state(pl.id)
        baseline = json.loads(state['mirror_baseline']) if state and state['mirror_baseline'] else {}
        current = {t.get('setVideoId'): saved_video(t) for t in snapshot['tracks'] if t.get('setVideoId')}
        present = {saved_video(t) for t in snapshot['tracks']}
        for item in baseline.get('items', []):
            if item['video_id'] not in present and item.get('handle') in current:
                aliases[item['video_id']] = current[item['handle']]
        if not any(e['ytm'] == pl.provider_playlist_id and e['identity'] == pl.account_id for e in restored):
            restored.append(dict(ytm=pl.provider_playlist_id, identity=pl.account_id,
                prev=[track['videoId'] for track in snapshot['tracks']], post_state=None,
                backup=backup_playlist(store,pl.id,now,client_for(pl),snapshot=snapshot), phase='pending'))
    result_video_ids = list(dict.fromkeys(aliases.get(v, v) for v in result_video_ids))
    retained = set(result_video_ids)
    plan = json.dumps(dict(members=[dict(id=p.id, account_id=p.account_id,
        provider_playlist_id=p.provider_playlist_id, playlist_scope_id=p.playlist_scope_id, title=p.title) for p in pls],
        videos=result_video_ids, keep=keep, draft_revision=reviewed_draft[1] if reviewed_draft else None))
    backups = old_undo.get('backups', [])
    action_id = previous.id if previous else None
    claims = ExitStack()
    keeper_claims = []

    def _record(extra=None):
        nonlocal action_id
        for entry in restored:
            post = entry["post_state"]
            entry["post"] = post["videos"] if post is not None else None
        params = json.dumps({"kept": summary["kept_title"], "deleted": summary["deleted"],
                                        "added": summary["added"], "removed": summary["removed"],
                                        "skipped": summary["skipped"],
                                        "members": [p.title for p in pls], **(extra or {})})
        undo = {"restored": restored, "backups": backups}
        if action_id is None:
            action_id = store.actions.record_action(
                APPLY_MERGE, params, plan, "executed", json.dumps(undo), now,
                reviewed_draft=reviewed_draft)
        else:
            action = store.actions.get_action(action_id)
            if action.status not in ("executed", "delete_pending", "delete_failed"):
                return  # an earlier recovery must never be overwritten
            undo.update({"deletions": json.loads(action.undo_json).get("deletions", [])})
            store.actions.update_action(action_id, deletion_status(undo), now,
                                        json.dumps(undo), params_json=params, plan_json=plan, target_claims=keeper_claims)

    try:
        # Freeze the reviewed draft and commit the backup and intent before mutation.
        _record()
        for pl in sorted(pls,key=lambda item:(item.account_id,item.provider_playlist_id)):
            store.actions.require_known_remote_outcome(pl.account_id,pl.provider_playlist_id, action_id=action_id)
        keeper_claims = store.actions.claim_forward_targets(action_id,'keeper',now, reconcile=previous is not None)
        for keeper_claim in keeper_claims:
            claims.callback(store.actions.release_deletion,keeper_claim)
        for pl in keepers:
            # This editor's membership and order replace any earlier alternate placement,
            # including when the new remote mutation later needs recovery.
            cancel_insertions(store, pl.id, now)
            entry = next(e for e in restored if e['ytm']==pl.provider_playlist_id and e['identity']==pl.account_id)
            if entry['phase'] == 'complete':
                if _capture_post(client_for(pl), pl.provider_playlist_id,
                                 expected_videos=result_video_ids) is None:
                    raise ValueError('The completed merge keeper no longer matches its selected contents')
                continue
            entry['phase'] = 'uncertain'
            _record()
            try:
                added, removed, skipped, expected = _reconcile(
                    client_for(pl), pl.provider_playlist_id, result_video_ids,
                    snapshot=keeper_snapshots.get((pl.account_id, pl.provider_playlist_id)))
            except PlaylistAddUncertain as exc:
                addition = AdditionOutcome(exc.confirmed, exc.skipped, exc)
                summary["added"] += addition.added
                summary["skipped"] += len(addition.skipped)
                entry = next(e for e in restored if e["ytm"] == pl.provider_playlist_id and e['identity']==pl.account_id)
                # This read may contain independent concurrent additions. It is
                # valid mirror data, but cannot establish ownership for Undo.
                entry["post_state"] = None
                entry["addition"] = addition.diagnostics()
                retain_addition_snapshot(store, pl.id, addition, now)
                raise
            summary["added"] += added
            summary["removed"] += removed
            summary["skipped"] += len(skipped)
            entry = next(e for e in restored if e["ytm"] == pl.provider_playlist_id and e['identity']==pl.account_id)
            entry["post_state"], post_snapshot = _capture_post_snapshot(
                client_for(pl), pl.provider_playlist_id, expected_videos=expected)
            if entry["post_state"] is None:
                raise ValueError("Couldn't verify the merged playlist contents. Refusing to delete any source. "
                                 "Re-sync and check again.")
            desired = [v for v in result_video_ids if v not in skipped]
            if expected != desired:
                # Use the current occurrence handles from the verified membership read.
                # Once positional writes start, that baseline is no longer Undo evidence.
                state, entry["post_state"] = entry["post_state"], None
                tracks = [{"videoId": video, "setVideoId": handle}
                          for video, handle in zip(expected, state["handles"])]
                indices = {track["videoId"]: index for index, track in enumerate(tracks)}
                apply_playlist_permutation(client_for(pl), pl.provider_playlist_id, tracks,
                                           [indices[video] for video in desired], saved_membership=True)
                entry["post_state"], post_snapshot = _capture_post_snapshot(
                    client_for(pl), pl.provider_playlist_id, expected_videos=desired)
                if entry["post_state"] is None:
                    raise ValueError("Couldn't verify the merged playlist order. Refusing to delete any source. "
                                     "Re-sync and check again.")
            store.playlists.accept_confirmed_remote_edit(pl.id, post_snapshot)
            entry['phase'] = 'failed' if skipped else 'complete'
            _record()
        if droppers:
            _record()
        for pl in droppers:
            if any(e['identity'] == pl.account_id and e['ytm'] == pl.provider_playlist_id
                   and e['phase'] == 'complete' for e in old_undo.get('deletions', [])):
                continue
            # Exclusions only apply to sources the editor could show, never unseen remote changes.
            excluded = {row[1] for row in _tracks_with_meta(store, pl.id) if row[1]} - retained
            _verify_and_delete(
                store, pl.id, client_for(pl), client_for(keepers[0]), keepers[0].provider_playlist_id, now,
                retained_video_ids=retained, excluded_video_ids=excluded, backups=backups,
                action_id=action_id)
            summary["deleted"].append(pl.title)
    except Exception as e:
        extra = {"partial": True, "error": str(e)}
        if isinstance(e, _MissingRequiredTracks):
            extra["missing_required"] = e.count
        _record(extra)  # partial merges must remain undoable
        raise
    else:
        _record()
    finally:
        claims.close()
    return summary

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
    projected, source_count = store.playlists.transfer_projection(playlist_id)
    if not projected:
        raise ActionInputError('playlist_transfer_no_exact_tracks')
    db_pid, attempt, create_remote = store.playlists.prepare_transfer_copy(
        playlist_id, target_account_id, src.title, now, projected)
    video_ids = [item['video_id'] for item in attempt['projection']]
    unresolved = source_count - len(projected)
    description = 'Copied by TuneConsole\n' + attempt['marker']
    if create_remote:
        # The marker and all local occurrences are durable before this call.
        try:
            new_pid = target_client.create_playlist(src.title, description)
        except Exception as exc:
            if http_status(exc) in (400, 401, 403):
                store.playlists.reject_transfer_create(db_pid, attempt['marker'])
            raise
        addition = account_additions(_add_items, target_client, new_pid, video_ids, prior_tracks=[])
    else:
        new_pid = store.playlists.find_transfer_create(
            db_pid, target_client, src.title, attempt['marker'])
        if not new_pid:
            raise ValueError('The pending YouTube playlist is not yet visible')
        detail = _remote_snapshot(target_client, new_pid)
        if attempt['marker'] not in (detail.get('description') or ''):
            raise ValueError('The pending YouTube playlist no longer has its creation marker')
        remote_videos = [track.get('playlistVideoId') or track['videoId']
                         for track in detail['tracks']]
        # Only a proven ordered prefix may be extended. An intervening remote
        # edit or a rejected middle occurrence must never be overwritten.
        if remote_videos == video_ids[:len(remote_videos)]:
            remainder = account_additions(_add_items, target_client, new_pid,
                video_ids[len(remote_videos):], prior_tracks=detail['tracks'])
            addition = AdditionOutcome(tuple(remote_videos) + remainder.confirmed,
                                      remainder.skipped, remainder.failure)
        else:
            remaining = deque(video_ids)
            skipped = []
            for video in remote_videos:
                while remaining and remaining[0] != video:
                    skipped.append(remaining.popleft())
                if not remaining:
                    raise ValueError('The pending YouTube playlist has changed')
                remaining.popleft()
            skipped.extend(remaining)
            addition = AdditionOutcome(tuple(remote_videos), tuple(skipped))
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
                    prior_tracks = _remote_snapshot(client, pl.provider_playlist_id)['tracks']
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
    confirm_playlist_write(
        lambda: client.edit_playlist(pl.provider_playlist_id, title=title),
        lambda: _remote_snapshot(client, pl.provider_playlist_id),
        lambda detail: detail.get("title") == title, "rename")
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
    snapshot = _remote_snapshot(client, pl.provider_playlist_id)
    tracks = snapshot["tracks"]
    index = next((i for i, track in enumerate(tracks) if track["videoId"] == video_id), None)
    if index is None or not tracks[index].get("setVideoId"):
        raise ValueError("track not found on YouTube (already removed?)")
    expected = tracks[:index] + tracks[index + 1:]
    verified_snapshot = None

    def _read_after_remove():
        nonlocal verified_snapshot
        verified_snapshot = _remote_snapshot(client, pl.provider_playlist_id)
        return verified_snapshot["tracks"]

    confirm_playlist_write(
        lambda: client.remove_playlist_items(pl.provider_playlist_id, [tracks[index]]),
        _read_after_remove,
        lambda actual: same_playlist_items(actual, expected), "track removal")
    cancel_insertions(store, playlist_id, now)
    if verified_snapshot is None:
        verified_snapshot = {**snapshot, "tracks": expected, "trackCount": len(expected)}
    store.playlists.accept_confirmed_remote_edit(playlist_id, verified_snapshot)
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
    tracks = _remote_snapshot(client, pl.provider_playlist_id)["tracks"]
    moved = next((i for i, track in enumerate(tracks) if track["videoId"] == video_id), None)
    if moved is None:
        raise ValueError("track not found on YouTube")
    successor = next((i for i, track in enumerate(tracks) if track["videoId"] == before_video_id), None)
    if before_video_id and successor is None:
        raise ValueError("the requested destination track is not on YouTube. Re-sync before reordering")
    target = [i for i in range(len(tracks)) if i != moved]
    target.insert(target.index(successor) if successor is not None else len(target), moved)
    apply_playlist_permutation(client, pl.provider_playlist_id, tracks, target, movable={moved})
    cancel_insertions(store, playlist_id, now)
    store.playlists.accept_confirmed_remote_edit(playlist_id,
        _remote_snapshot(client, pl.provider_playlist_id))
    return {"ok": True}


def execute_planned(store, action_id, clients, now) -> None:
    """Execute a stored delete plan: remote-verify the keeper still holds every track of the copy
    being deleted, back it up, delete it, and prune the row. Recorded as an undoable 'plan' action."""
    action = store.actions.get_action(action_id)
    if action is None:
        raise ValueError(f"no such action {action_id}")
    if action.status == "delete_pending":
        from yt_playlist.library.playlist_deletion import reconcile_deletion
        result = reconcile_deletion(store, action_id, clients, now)
        if result.status != "executed":
            raise ValueError("The playlist still exists. Review the saved deletion in the Action Log.")
        return
    if action.status != "planned":
        raise ValueError(f"action {action_id} is {action.status}, not planned")
    pe = deserialize_plan(action)
    if pe.mode != "delete":
        raise ValueError(f"unknown stored mode {pe.mode!r}")
    plan = pe.plan
    src_pl = store.playlists.get_playlist(plan.source_playlist_id)
    tgt_pl = store.playlists.get_playlist(plan.target_playlist_id)
    if src_pl is None or tgt_pl is None:
        raise ValueError("source/target playlist no longer exists")
    _require_distinct_playlists(src_pl, tgt_pl)
    _verify_and_delete(
        store, plan.source_playlist_id, clients[src_pl.account_id], clients[tgt_pl.account_id],
        tgt_pl.provider_playlist_id, now, action_id=action_id)
