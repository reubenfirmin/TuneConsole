"""Planned merge execution and remote verification helpers."""
import json
import logging
from collections import deque
from dataclasses import dataclass, asdict
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.util.matching import fuzzy_ratio, normalize, track_artist
from yt_playlist.library.playlist_backups import backup_playlist, backup_playlist_local
from yt_playlist.controllers.youtube.playlist_positions import cancel_insertions
from yt_playlist.controllers.youtube.playlist_snapshot import read_playlist, saved_video
from yt_playlist.controllers.youtube.playlist_deletion import (
    delete_backed_up, pending_deletion)
from yt_playlist.util.action_kinds import APPLY_MERGE, PLAN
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


def _remote_keys(client, provider_playlist_id):
    """Exact remote video IDs, or None if the complete contents cannot be established."""
    try:
        detail = read_playlist(client, provider_playlist_id)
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
        source_snapshot = read_playlist(source_client, source.provider_playlist_id)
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

def _entry_tid(entry):
    video = entry.get('primary_video_id')
    return 'v:' + video if video else 'k:' + entry['identity_key']


def _entry_tuple(entry, *, keep_id):
    return (
        entry['id'] if keep_id else None,
        entry['track_source_id'],
        entry['recording_id'],
        entry['recording_reference'],
        entry['playback_source_policy'],
        entry['source_pin_id'],
    )


def _merged_keeper_entries(store, keeper_entries, all_entries, *, ordered_tids=None, result_video_ids=()):
    """Build the keeper's ordered local occurrences, preserving existing occurrence IDs."""
    by_key = {}
    if ordered_tids is not None:
        keys = list(dict.fromkeys(ordered_tids))
        key_fn = _entry_tid
    else:
        keys = list(dict.fromkeys(v for v in result_video_ids if v))
        key_fn = lambda entry: entry.get('primary_video_id')

    keeper_pool = {}
    for entry in keeper_entries:
        key = key_fn(entry)
        if key:
            keeper_pool.setdefault(key, deque()).append(entry)
    for entry in all_entries:
        key = key_fn(entry)
        if key and key not in by_key:
            by_key[key] = entry

    merged, kept_ids, added = [], set(), 0
    for key in keys:
        owned = keeper_pool.get(key)
        if owned:
            entry = owned.popleft()
            merged.append(_entry_tuple(entry, keep_id=True))
            kept_ids.add(entry['id'])
        elif key in by_key:
            merged.append(_entry_tuple(by_key[key], keep_id=False))
            added += 1
        elif ordered_tids is None:
            track_id = store.tracks.track_ids_for_videos([key]).get(key)
            if track_id is not None:
                subject = store.tracks.catalog_subject(track_id)
                merged.append((None, track_id, subject['recording_id'], None, None, None))
                added += 1
    removed = sum(1 for entry in keeper_entries if entry['id'] not in kept_ids)
    return merged, added, removed


def _validate_merge_playlists(store, playlist_ids, keep):
    pls = [store.playlists.get_playlist(pid) for pid in playlist_ids]
    if any(p is None for p in pls) or len(pls) < 2:
        raise ActionInputError('playlist_missing')
    by_scope = {}
    for playlist in pls:
        duplicate = by_scope.get(playlist.playlist_scope_id)
        if duplicate is not None:
            _require_distinct_playlists(duplicate, playlist)
        by_scope[playlist.playlist_scope_id] = playlist

    keep_all = (str(keep) == "all")
    try:
        keep_id = None if keep_all else int(keep)
    except (ValueError, TypeError):
        raise ActionInputError('merge_keeper_required') from None
    keepers = pls if keep_all else [p for p in pls if p.id == keep_id]
    if not keepers:
        raise ActionInputError('merge_keeper_required')
    # YouTube auto-manages system playlists (Liked Music, Episodes for Later). Refuse as keeper or dropper.
    if any(p.provider_playlist_id in SYSTEM_PLAYLIST_IDS for p in keepers):
        raise ActionInputError('merge_system_keeper')
    droppers = [] if keep_all else [p for p in pls if p.id != int(keep)]
    if any(p.provider_playlist_id in SYSTEM_PLAYLIST_IDS for p in droppers):
        raise ActionInputError('playlist_system_removal')

    saved_by_id, all_entries = {}, []
    for pl in pls:
        saved = store.playlists.device_playlist(pl.id)
        if saved is None:
            raise ActionInputError('playlist_missing')
        saved_by_id[pl.id] = saved
        all_entries.extend(saved['entries'])
    return pls, keepers, droppers, saved_by_id, all_entries


def _prepare_keeper_plans(store, keepers, saved_by_id, all_entries, now, *, ordered_tids, result_video_ids):
    keeper_plans, total_added, total_removed = [], 0, 0
    for pl in keepers:
        keeper_entries = saved_by_id[pl.id]['entries']
        merged_entries, added, removed = _merged_keeper_entries(
            store, keeper_entries, all_entries,
            ordered_tids=ordered_tids, result_video_ids=result_video_ids)
        total_added += added
        total_removed += removed
        keeper_backup = backup_playlist_local(store, pl.id, now)
        prev_videos = [e['primary_video_id'] for e in keeper_entries if e.get('primary_video_id')]
        keeper_plans.append((pl, merged_entries, keeper_backup, prev_videos))
    return keeper_plans, total_added, total_removed


def _prepare_dropper_deletions(store, droppers, now):
    backups, deletions, deleted_titles = [], [], []
    for pl in droppers:
        dropper_backup = backup_playlist_local(store, pl.id, now)
        backups.append(dropper_backup)
        if pl.provider_playlist_id:
            deletions.append({
                'identity': pl.account_id,
                'ytm': pl.provider_playlist_id,
                'title': pl.title,
                'backup': dropper_backup,
                'phase': 'prepared',
                'playlist_id': pl.id,
            })
        deleted_titles.append(pl.title)
    return backups, deletions, deleted_titles


@finalizer
def _publish_merge_result(store, pls, droppers, keeper_plans, backups, deletions, summary,
                          plan_videos, keep, now, reviewed_draft):
    restored = []
    with atomic_write(store):
        for pl, merged_entries, keeper_backup, prev_videos in keeper_plans:
            cancel_insertions(store, pl.id, now)
            post_revision = store.playlists.replace_device_playlist(pl.id, merged_entries, now=now)
            if post_revision is None:
                raise ActionInputError('playlist_missing')
            updated = store.playlists.device_playlist(pl.id)
            post_videos = [e['primary_video_id'] for e in (updated['entries'] if updated else ())
                           if e.get('primary_video_id')]
            restored.append({
                'playlist_id': pl.id,
                'ytm': pl.provider_playlist_id,
                'identity': pl.account_id,
                'prev': prev_videos,
                'post': post_videos,
                'post_local_revision': post_revision,
                'backup': keeper_backup,
                'phase': 'complete',
                'local': True,
            })
        for pl in droppers:
            store.playlists.remove_playlist(pl.id)
        params = json.dumps({
            'kept': summary['kept_title'],
            'kept_ytm': summary['kept_ytm'],
            'deleted': summary['deleted'],
            'added': summary['added'],
            'removed': summary['removed'],
            'skipped': 0,
            'members': [p.title for p in pls],
        })
        plan = json.dumps({
            'members': [
                {
                    'id': p.id,
                    'account_id': p.account_id,
                    'provider_playlist_id': p.provider_playlist_id,
                    'playlist_scope_id': p.playlist_scope_id,
                    'title': p.title,
                }
                for p in pls
            ],
            'videos': plan_videos,
            'keep': keep,
            'draft_revision': reviewed_draft[1] if reviewed_draft else None,
        })
        undo = {'restored': restored, 'backups': backups}
        if deletions:
            undo['deletions'] = deletions
        status = 'delete_pending' if deletions else 'executed'
        store.actions.record_action(
            APPLY_MERGE, params, plan, status, json.dumps(undo), now,
            reviewed_draft=reviewed_draft)


def apply_result(store, clients, playlist_ids, result_video_ids, keep, now, *,
                 reviewed_draft=None, ordered_tids=None) -> dict:
    """Instant local-first N-way merge; background workers mirror keepers and delete remote sources.

    keep == "all": set every playlist in playlist_ids to the result (keep them all).
    keep == <playlist id>: set that one to the result and retire the others (each backed up first).
    """
    pls, keepers, droppers, saved_by_id, all_entries = _validate_merge_playlists(
        store, playlist_ids, keep)
    keeper_plans, total_added, total_removed = _prepare_keeper_plans(
        store, keepers, saved_by_id, all_entries, now,
        ordered_tids=ordered_tids, result_video_ids=result_video_ids)
    backups, deletions, deleted_titles = _prepare_dropper_deletions(store, droppers, now)
    plan_videos = list(dict.fromkeys(v for v in result_video_ids if v))
    summary = {
        'added': total_added,
        'removed': total_removed,
        'skipped': 0,
        'deleted': deleted_titles,
        'kept_ytm': keepers[0].provider_playlist_id,
        'kept_title': keepers[0].title,
        'has_remote_deletions': bool(deletions),
    }
    _publish_merge_result(
        store, pls, droppers, keeper_plans, backups, deletions, summary,
        plan_videos, keep, now, reviewed_draft)
    return summary


def execute_planned(store, action_id, clients, now) -> None:
    """Execute a stored delete plan: remote-verify the keeper still holds every track of the copy
    being deleted, back it up, delete it, and prune the row. Recorded as an undoable 'plan' action."""
    action = store.actions.get_action(action_id)
    if action is None:
        raise ValueError(f"no such action {action_id}")
    if action.status == "delete_pending":
        from yt_playlist.controllers.youtube.playlist_deletion import reconcile_deletion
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
